#include "radio.h"

#include <SDL.h>
#ifdef HAVE_PORTAUDIO
#include <portaudio.h>
#endif
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/error.h>
#include <libavutil/mem.h>
#include <libavutil/time.h>
#include <libswresample/swresample.h>

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

enum {
    RATE = 48000, CHANNELS = 2, CAPACITY = RATE * 3 / 2, PREFILL = RATE * 35 / 100,
    MAX_RETRIES = 6
};

struct Player {
    const char *record_dir;
    Sink preference;
    const Station *station;
    pthread_t worker;
    bool joinable;
    atomic_bool stop;
    atomic_bool want_record;
    int64_t deadline;

    pthread_mutex_t lock;
    Status status;
    int64_t played;
    float pcm[CAPACITY * CHANNELS];
    size_t read_at;
    size_t queued;

    bool sdl_initialized;
    SDL_AudioDeviceID sdl;
#ifdef HAVE_PORTAUDIO
    bool pa_initialized;
    PaStream *pa;
#endif
    Sink active_sink;
};

typedef struct {
    Player *player;
    AVFormatContext *input;
    AVFormatContext *recording;
    AVCodecContext *decoder;
    SwrContext *resampler;
    AVPacket *packet;
    AVPacket *copy;
    AVFrame *frame;
    float *samples;
    unsigned sample_bytes;
    AVChannelLayout input_layout;
    int input_rate;
    int input_format;
    bool recording_failed;
    bool playing;
    char title[TITLE_SIZE];
    char playing_title[TITLE_SIZE];
    char path[1024];
} Connection;

static const char *tag(const AVFormatContext *format, const char *key)
{
    const AVDictionaryEntry *entry = av_dict_get(format->metadata, key, NULL, 0);
    return entry ? entry->value : "";
}

static void set_state(Player *player, PlayState state, const char *message)
{
    pthread_mutex_lock(&player->lock);
    player->status.state = state;
    snprintf(player->status.message, sizeof(player->status.message), "%s", message);
    pthread_mutex_unlock(&player->lock);
}

static void set_error(Player *player, const char *operation, const char *detail)
{
    pthread_mutex_lock(&player->lock);
    snprintf(player->status.error, sizeof(player->status.error), "%s: %s", operation, detail);
    pthread_mutex_unlock(&player->lock);
}

static void fill_audio(Player *player, float *output, size_t frames)
{
    memset(output, 0, frames * CHANNELS * sizeof(*output));
    if (pthread_mutex_trylock(&player->lock) != 0)
        return;

    const size_t available = frames < player->queued ? frames : player->queued;
    if (available < frames)
        player->status.underruns++;
    float gain = player->status.muted ? 0.0f : player->status.volume / 100.0f;
    for (size_t i = 0; i < available; i++) {
        size_t offset = ((player->read_at + i) % CAPACITY) * CHANNELS;
        output[i * CHANNELS] = player->pcm[offset] * gain;
        output[i * CHANNELS + 1] = player->pcm[offset + 1] * gain;
    }
    player->read_at = (player->read_at + available) % CAPACITY;
    player->queued -= available;
    player->played += (int64_t)available;
    pthread_mutex_unlock(&player->lock);
}

static void sdl_fill(void *user, Uint8 *output, int bytes)
{
    fill_audio(user, (float *)output, (size_t)bytes / (CHANNELS * sizeof(float)));
}

static bool open_sdl(Player *player)
{
    if (!player->sdl_initialized) {
        if (SDL_InitSubSystem(SDL_INIT_AUDIO) != 0)
            return false;
        player->sdl_initialized = true;
    }
    if (!player->sdl) {
        SDL_AudioSpec request = {0};
        request.freq = RATE;
        request.format = AUDIO_F32SYS;
        request.channels = CHANNELS;
        request.samples = 1024;
        request.callback = sdl_fill;
        request.userdata = player;
        player->sdl = SDL_OpenAudioDevice(NULL, 0, &request, NULL, 0);
    }
    return player->sdl != 0;
}

#ifdef HAVE_PORTAUDIO
static int pa_fill(const void *input, void *output, unsigned long frames,
                   const PaStreamCallbackTimeInfo *times, PaStreamCallbackFlags flags,
                   void *user)
{
    (void)input;
    (void)times;
    (void)flags;
    fill_audio(user, output, frames);
    return paContinue;
}

static bool open_portaudio(Player *player)
{
    if (!player->pa_initialized) {
        if (Pa_Initialize() != paNoError)
            return false;
        player->pa_initialized = true;
    }
    if (!player->pa && Pa_OpenDefaultStream(&player->pa, 0, CHANNELS, paFloat32, RATE,
                                           paFramesPerBufferUnspecified, pa_fill,
                                           player) != paNoError) {
        player->pa = NULL;
        return false;
    }
    return true;
}
#endif

static bool open_audio(Player *player)
{
    Sink preference = player->preference;
#ifdef HAVE_PORTAUDIO
#ifdef __APPLE__
    if (preference == SINK_AUTO && open_portaudio(player)) {
        player->active_sink = SINK_PORTAUDIO;
        return true;
    }
#endif
#endif
    if (preference != SINK_PORTAUDIO && open_sdl(player)) {
        player->active_sink = SINK_SDL;
        return true;
    }
#ifdef HAVE_PORTAUDIO
    if (preference != SINK_SDL && open_portaudio(player)) {
        player->active_sink = SINK_PORTAUDIO;
        return true;
    }
#endif
    const char *detail = SDL_GetError();
    if (preference == SINK_PORTAUDIO)
        detail = "PortAudio unavailable or no output device";
    else if (!*detail)
        detail = "no output device";
    set_error(player, "audio device", detail);
    return false;
}

static bool start_audio(Player *player)
{
#ifdef HAVE_PORTAUDIO
    if (player->active_sink == SINK_PORTAUDIO) {
        PaError result = Pa_StartStream(player->pa);
        if (result != paNoError) {
            set_error(player, "audio device", Pa_GetErrorText(result));
            return false;
        }
        return true;
    }
#endif
    SDL_PauseAudioDevice(player->sdl, 0);
    return true;
}

static void pause_audio(Player *player)
{
    /* Keep the SDL device open across stations for the OpenBSD sndio backend. */
    if (player->active_sink == SINK_SDL && player->sdl)
        SDL_PauseAudioDevice(player->sdl, 1);
#ifdef HAVE_PORTAUDIO
    if (player->active_sink == SINK_PORTAUDIO && player->pa &&
        Pa_IsStreamActive(player->pa) == 1)
        Pa_AbortStream(player->pa);
#endif
    pthread_mutex_lock(&player->lock);
    player->read_at = 0;
    player->queued = 0;
    pthread_mutex_unlock(&player->lock);
}

static bool queue_audio(Player *player, const float *samples, size_t frames)
{
    while (frames && !atomic_load(&player->stop)) {
        pthread_mutex_lock(&player->lock);
        size_t end = (player->read_at + player->queued) % CAPACITY;
        size_t room = CAPACITY - player->queued;
        if (room > CAPACITY - end)
            room = CAPACITY - end;
        size_t appended = frames < room ? frames : room;
        memcpy(player->pcm + end * CHANNELS, samples, appended * CHANNELS * sizeof(*samples));
        player->queued += appended;
        pthread_mutex_unlock(&player->lock);
        if (!appended)
            av_usleep(5000);
        samples += appended * CHANNELS;
        frames -= appended;
    }
    return frames == 0;
}

static int interrupt_input(void *user)
{
    Player *player = user;
    return atomic_load(&player->stop) ||
        (player->deadline && av_gettime_relative() >= player->deadline);
}

static void read_title(Connection *connection)
{
    const char *title = tag(connection->input, "StreamTitle");
    char trimmed[TITLE_SIZE];
    title += strspn(title, " \t\r\n");
    snprintf(trimmed, sizeof(trimmed), "%s", title);
    size_t len = strlen(trimmed);
    while (len && strchr(" \t\r\n", trimmed[len - 1]))
        trimmed[--len] = '\0';
    if (strcmp(trimmed, connection->title) == 0)
        return;

    snprintf(connection->title, sizeof(connection->title), "%s", trimmed);
    Player *player = connection->player;
    pthread_mutex_lock(&player->lock);
    if (!atomic_load(&player->stop)) {
        Status *status = &player->status;
        snprintf(status->title, sizeof(status->title), "%s", trimmed);
        if (connection->playing && *trimmed && strcmp(trimmed, connection->playing_title) != 0) {
            if (*connection->playing_title) {
                if (status->history_count < TRACK_LIMIT)
                    status->history_count++;
                memmove(status->history + 1, status->history,
                        (status->history_count - 1) * sizeof(status->history[0]));
                snprintf(status->history[0], sizeof(status->history[0]), "%s",
                         connection->playing_title);
            }
            snprintf(connection->playing_title, sizeof(connection->playing_title), "%s", trimmed);
        }
    }
    pthread_mutex_unlock(&player->lock);
}

static int make_directories(const char *directory)
{
    char *path = strdup(directory);
    if (!path)
        return AVERROR(ENOMEM);

    int error = 0;
    for (char *end = path + (*path == '/');; end++) {
        if (*end == '/' || *end == '\0') {
            char delimiter = *end;
            *end = '\0';
            if (mkdir(path, 0755) != 0 && errno != EEXIST) {
                error = AVERROR(errno);
                break;
            }
            if (!delimiter)
                break;
            *end = delimiter;
        }
    }
    free(path);
    return error;
}

static int reserve_recording_path(Connection *connection)
{
    Player *player = connection->player;
    int result = make_directories(player->record_dir);
    if (result < 0)
        return result;

    char station[100];
    snprintf(station, sizeof(station), "%s", player->station->name);
    for (char *ch = station; *ch; ch++)
        if (*ch == '/' || (*ch >= 0 && *ch < ' '))
            *ch = '_';

    char stamp[32];
    time_t now = time(NULL);
    struct tm local;
    if (!localtime_r(&now, &local) || !strftime(stamp, sizeof(stamp), "%Y%m%d-%H%M%S", &local))
        return AVERROR(EINVAL);

    for (unsigned part = 1; part <= 9999; part++) {
        int len = snprintf(connection->path, sizeof(connection->path), "%s/%s-%s-part%u.mka",
                           player->record_dir, station, stamp, part);
        if (len < 0 || (size_t)len >= sizeof(connection->path))
            return AVERROR(ENAMETOOLONG);
        int fd = open(connection->path, O_WRONLY | O_CREAT | O_EXCL, 0644);
        if (fd >= 0) {
            close(fd);
            return 0;
        }
        if (errno != EEXIST)
            return AVERROR(errno);
    }
    return AVERROR(EEXIST);
}

static int open_recording(Connection *connection, const AVStream *input)
{
    int error = reserve_recording_path(connection);
    if (error < 0)
        return error;
    AVFormatContext *output = NULL;
    error = avformat_alloc_output_context2(&output, NULL, "matroska", connection->path);
    if (error < 0)
        goto fail;
    AVStream *stream = avformat_new_stream(output, NULL);
    if (!stream) {
        error = AVERROR(ENOMEM);
        goto fail;
    }
    error = avcodec_parameters_copy(stream->codecpar, input->codecpar);
    if (error < 0)
        goto fail;
    stream->codecpar->codec_tag = 0;
    stream->time_base = input->time_base;
    char file_url[sizeof(connection->path) + sizeof("file:")];
    snprintf(file_url, sizeof(file_url), "file:%s", connection->path);
    error = avio_open(&output->pb, file_url, AVIO_FLAG_WRITE);
    if (error < 0)
        goto fail;
    error = avformat_write_header(output, NULL);
    if (error < 0)
        goto fail;
    connection->recording = output;
    Player *player = connection->player;
    pthread_mutex_lock(&player->lock);
    snprintf(player->status.recording, sizeof(player->status.recording), "%s", connection->path);
    pthread_mutex_unlock(&player->lock);
    return 0;

fail:
    if (output) {
        avio_closep(&output->pb);
        avformat_free_context(output);
    }
    unlink(connection->path);
    return error;
}

static void close_recording(Connection *connection)
{
    if (!connection->recording)
        return;
    int error = av_write_trailer(connection->recording);
    int close_error = avio_closep(&connection->recording->pb);
    avformat_free_context(connection->recording);
    connection->recording = NULL;
    Player *player = connection->player;
    pthread_mutex_lock(&player->lock);
    player->status.recording[0] = '\0';
    pthread_mutex_unlock(&player->lock);
    if (error < 0 || close_error < 0) {
        char message[AV_ERROR_MAX_STRING_SIZE];
        av_strerror(error < 0 ? error : close_error, message, sizeof(message));
        set_error(player, "close recording", message);
    }
}

static void record_packet(Connection *connection, const AVStream *input)
{
    Player *player = connection->player;
    if (!atomic_load(&player->want_record)) {
        close_recording(connection);
        connection->recording_failed = false;
        return;
    }
    if (connection->recording_failed)
        return;
    int result = connection->recording ? 0 : open_recording(connection, input);
    if (result >= 0)
        result = av_packet_ref(connection->copy, connection->packet);
    if (result >= 0) {
        AVPacket *packet = connection->copy;
        packet->stream_index = 0;
        packet->pos = -1;
        av_packet_rescale_ts(packet, input->time_base, connection->recording->streams[0]->time_base);
        result = av_interleaved_write_frame(connection->recording, packet);
        av_packet_unref(packet);
    }
    if (result < 0) {
        close_recording(connection);
        connection->recording_failed = true;
        char message[AV_ERROR_MAX_STRING_SIZE];
        av_strerror(result, message, sizeof(message));
        set_error(player, "recording", message);
    }
}

static int resample_frame(Connection *connection)
{
    AVFrame *frame = connection->frame;
    if (!connection->resampler || connection->input_rate != frame->sample_rate ||
        connection->input_format != frame->format ||
        av_channel_layout_compare(&connection->input_layout, &frame->ch_layout) != 0) {
        swr_free(&connection->resampler);
        av_channel_layout_uninit(&connection->input_layout);
        int error = av_channel_layout_copy(&connection->input_layout, &frame->ch_layout);
        if (error < 0)
            return error;
        AVChannelLayout stereo = AV_CHANNEL_LAYOUT_STEREO;
        error = swr_alloc_set_opts2(&connection->resampler, &stereo, AV_SAMPLE_FMT_FLT, RATE,
                                    &connection->input_layout, frame->format, frame->sample_rate,
                                    0, NULL);
        if (error < 0)
            return error;
        error = swr_init(connection->resampler);
        if (error < 0)
            return error;
        connection->input_rate = frame->sample_rate;
        connection->input_format = frame->format;
    }

    int capacity = swr_get_out_samples(connection->resampler, frame->nb_samples);
    if (capacity < 0)
        return capacity;
    av_fast_malloc(&connection->samples, &connection->sample_bytes,
                   (size_t)capacity * CHANNELS * sizeof(float));
    if (!connection->samples)
        return AVERROR(ENOMEM);
    uint8_t *samples[] = {(uint8_t *)connection->samples};
    int count = swr_convert(connection->resampler, samples, capacity,
                            (const uint8_t **)frame->extended_data, frame->nb_samples);
    if (count < 0)
        return count;

    Player *player = connection->player;
    /* Start before a large decoded frame can fill the ring and block the producer. */
    if (!connection->playing) {
        pthread_mutex_lock(&player->lock);
        size_t buffered = player->queued;
        pthread_mutex_unlock(&player->lock);
        if (buffered + (size_t)count >= PREFILL) {
            size_t prefill = buffered < PREFILL ? PREFILL - buffered : 0;
            if (!queue_audio(player, connection->samples, prefill))
                return AVERROR_EXIT;
            if (!start_audio(player))
                return AVERROR_EXTERNAL;
            connection->playing = true;
            snprintf(connection->playing_title, sizeof(connection->playing_title), "%s",
                     connection->title);
            set_state(player, PLAYING, "");
            return queue_audio(player, connection->samples + prefill * CHANNELS,
                               (size_t)count - prefill) ? 0 : AVERROR_EXIT;
        }
    }
    return queue_audio(player, connection->samples, (size_t)count) ? 0 : AVERROR_EXIT;
}

static int decode_packet(Connection *connection)
{
    int error = avcodec_send_packet(connection->decoder, connection->packet);
    if (error < 0)
        return error == AVERROR_INVALIDDATA ? 0 : error;
    while ((error = avcodec_receive_frame(connection->decoder, connection->frame)) >= 0) {
        error = resample_frame(connection);
        av_frame_unref(connection->frame);
        if (error < 0)
            return error;
    }
    return error == AVERROR(EAGAIN) || error == AVERROR_INVALIDDATA ? 0 : error;
}

static int open_input(Connection *connection)
{
    Player *player = connection->player;
    AVDictionary *options = NULL;
    av_dict_set(&options, "icy", "1", 0);
    av_dict_set(&options, "rw_timeout", "8000000", 0);
    connection->input = avformat_alloc_context();
    if (!connection->input) {
        av_dict_free(&options);
        return AVERROR(ENOMEM);
    }
    connection->input->interrupt_callback = (AVIOInterruptCB){interrupt_input, player};
    player->deadline = av_gettime_relative() + 8000000;
    int result = avformat_open_input(&connection->input, player->station->url, NULL, &options);
    av_dict_free(&options);
    if (result >= 0) {
        player->deadline = av_gettime_relative() + 8000000;
        result = avformat_find_stream_info(connection->input, NULL);
    }
    player->deadline = 0;
    return result;
}

static int play_connection(Connection *connection)
{
    Player *player = connection->player;
    int error = open_input(connection);
    if (error < 0 || atomic_load(&player->stop))
        return error < 0 ? error : AVERROR_EXIT;

    const AVCodec *codec = NULL;
    int index = av_find_best_stream(connection->input, AVMEDIA_TYPE_AUDIO, -1, -1, &codec, 0);
    if (index < 0)
        return index;
    AVStream *stream = connection->input->streams[index];
    connection->decoder = avcodec_alloc_context3(codec);
    connection->packet = av_packet_alloc();
    connection->copy = av_packet_alloc();
    connection->frame = av_frame_alloc();
    if (!connection->decoder || !connection->packet || !connection->copy || !connection->frame)
        return AVERROR(ENOMEM);
    error = avcodec_parameters_to_context(connection->decoder, stream->codecpar);
    if (error >= 0)
        error = avcodec_open2(connection->decoder, codec, NULL);
    if (error < 0)
        return error;
    if (!open_audio(player))
        return AVERROR_EXTERNAL;

    AVFormatContext *input = connection->input;
    int64_t bitrate = stream->codecpar->bit_rate;
    if (bitrate <= 0)
        bitrate = input->bit_rate;
    pthread_mutex_lock(&player->lock);
    Status *status = &player->status;
    snprintf(status->codec, sizeof(status->codec), "%s", codec->name);
    snprintf(status->backend, sizeof(status->backend), "%s", player->active_sink == SINK_SDL ?
             SDL_GetCurrentAudioDriver() : "portaudio");
    snprintf(status->icy_name, sizeof(status->icy_name), "%s", tag(input, "icy-name"));
    snprintf(status->icy_genre, sizeof(status->icy_genre), "%s", tag(input, "icy-genre"));
    status->sample_rate = stream->codecpar->sample_rate;
    int64_t kbps = bitrate > 0 ? bitrate / 1000 : strtol(tag(input, "icy-br"), NULL, 10);
    status->bitrate = kbps > 0 && kbps <= INT_MAX ? (int)kbps : 0;
    status->title[0] = '\0';
    status->error[0] = '\0';
    pthread_mutex_unlock(&player->lock);
    read_title(connection);
    set_state(player, BUFFERING, "buffering");

    while (!atomic_load(&player->stop)) {
        player->deadline = av_gettime_relative() + 8000000;
        error = av_read_frame(input, connection->packet);
        player->deadline = 0;
        if (error < 0)
            return error;
        if (connection->packet->stream_index == index) {
            read_title(connection);
            record_packet(connection, stream);
            error = decode_packet(connection);
        }
        av_packet_unref(connection->packet);
        if (error < 0)
            return error;
    }
    return AVERROR_EXIT;
}

static void *play_worker(void *user)
{
    Player *player = user;
    for (int retry = 0; !atomic_load(&player->stop); retry++) {
        Connection connection = {.player = player};
        set_state(player, CONNECTING, "connecting");
        int error = play_connection(&connection);
        pause_audio(player);
        close_recording(&connection);
        av_free(connection.samples);
        swr_free(&connection.resampler);
        av_channel_layout_uninit(&connection.input_layout);
        av_packet_free(&connection.copy);
        av_packet_free(&connection.packet);
        av_frame_free(&connection.frame);
        avcodec_free_context(&connection.decoder);
        avformat_close_input(&connection.input);

        if (atomic_load(&player->stop))
            break;
        if (error != AVERROR_EXTERNAL) {
            char message[AV_ERROR_MAX_STRING_SIZE];
            av_strerror(error, message, sizeof(message));
            set_error(player, "stream", message);
        }
        if (retry == MAX_RETRIES)
            break;

        int wait = retry < 3 ? 2 << retry : 10;
        char message[128];
        snprintf(message, sizeof(message), "reconnecting (%d/%d) in %ds",
                 retry + 1, MAX_RETRIES, wait);
        set_state(player, RECONNECTING, message);
        for (int tick = 0; tick < wait * 20 && !atomic_load(&player->stop); tick++)
            av_usleep(50000);
    }
    if (atomic_load(&player->stop))
        set_state(player, STOPPED, "stopped");
    else
        set_state(player, FAILED, "unable to play");
    return NULL;
}

Player *player_create(const char *record_dir, Sink preference)
{
    Player *player = calloc(1, sizeof(*player));
    if (!player)
        return NULL;
    if (pthread_mutex_init(&player->lock, NULL) != 0) {
        free(player);
        return NULL;
    }
    atomic_init(&player->stop, false);
    atomic_init(&player->want_record, false);
    player->status.volume = 80;
    player->record_dir = record_dir;
    player->preference = preference;
    return player;
}

void player_stop(Player *player)
{
    if (!player->joinable)
        return;
    atomic_store(&player->stop, true);
    pthread_join(player->worker, NULL);
    player->joinable = false;
}

void player_play(Player *player, const Station *station)
{
    player_stop(player);
    player->station = station;
    atomic_store(&player->stop, false);
    atomic_store(&player->want_record, false);
    pthread_mutex_lock(&player->lock);
    player->played = 0;
    Status *status = &player->status;
    status->state = CONNECTING;
    snprintf(status->message, sizeof(status->message), "connecting");
    status->codec[0] = status->title[0] = status->error[0] = status->backend[0] = '\0';
    status->icy_name[0] = status->icy_genre[0] = '\0';
    status->sample_rate = status->bitrate = 0;
    status->underruns = 0;
    pthread_mutex_unlock(&player->lock);
    int error = pthread_create(&player->worker, NULL, play_worker, player);
    if (error) {
        set_error(player, "playback thread", strerror(error));
        set_state(player, FAILED, "unable to play");
    } else {
        player->joinable = true;
    }
}

void player_status(Player *player, Status *status)
{
    pthread_mutex_lock(&player->lock);
    *status = player->status;
    status->elapsed = (double)player->played / RATE;
    status->buffered = (double)player->queued / RATE;
    pthread_mutex_unlock(&player->lock);
}

void player_adjust_volume(Player *player, int delta)
{
    pthread_mutex_lock(&player->lock);
    int volume = player->status.volume + delta;
    player->status.volume = volume < 0 ? 0 : volume > 100 ? 100 : volume;
    pthread_mutex_unlock(&player->lock);
}

void player_toggle_mute(Player *player)
{
    pthread_mutex_lock(&player->lock);
    player->status.muted = !player->status.muted;
    pthread_mutex_unlock(&player->lock);
}

void player_toggle_record(Player *player)
{
    atomic_store(&player->want_record, !atomic_load(&player->want_record));
}

void player_destroy(Player *player)
{
    player_stop(player);
    if (player->sdl)
        SDL_CloseAudioDevice(player->sdl);
    if (player->sdl_initialized)
        SDL_QuitSubSystem(SDL_INIT_AUDIO);
#ifdef HAVE_PORTAUDIO
    if (player->pa)
        Pa_CloseStream(player->pa);
    if (player->pa_initialized)
        Pa_Terminate();
#endif
    pthread_mutex_destroy(&player->lock);
    free(player);
}
