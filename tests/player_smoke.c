#include "radio.h"

#include <libavutil/time.h>
#include <stdio.h>
#include <stdlib.h>

static bool wait_for_audio(Player *player)
{
    int64_t deadline = av_gettime_relative() + 3000000;
    Status status;
    do {
        player_status(player, &status);
        if (status.state == PLAYING && status.elapsed > 0 && *status.recording)
            return true;
        av_usleep(10000);
    } while (av_gettime_relative() < deadline);
    fprintf(stderr, "playback timed out (%s) %s\n", status.message, status.error);
    return false;
}

int main(int argc, char **argv)
{
    if (argc != 2)
        return 2;
    char input[1024], output[1024];
    int input_length = snprintf(input, sizeof(input), "%s/input.wav", argv[1]);
    int output_length = snprintf(output, sizeof(output), "%s/recordings", argv[1]);
    if (input_length < 0 || (size_t)input_length >= sizeof(input) ||
        output_length < 0 || (size_t)output_length >= sizeof(output))
        return 2;

    Station station = {"Local fixture", input};
    Player *player = player_create(output, SINK_SDL);
    if (!player)
        return 1;
    bool ok = true;
    for (int cycle = 0; cycle < 3; cycle++) {
        player_play(player, &station);
        player_toggle_record(player);
        ok = wait_for_audio(player);
        player_stop(player);
        Status status;
        player_status(player, &status);
        if (!ok || status.state != STOPPED || *status.recording) {
            ok = false;
            break;
        }
    }

    player_destroy(player);
    if (ok)
        puts("Three SDL playback, recording and stop cycles passed.");
    return ok ? 0 : 1;
}
