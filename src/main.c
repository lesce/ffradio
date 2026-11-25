#include "radio.h"

#include <json-c/json.h>
#include <libavformat/avformat.h>
#include <libavutil/file.h>
#include <limits.h>
#include <locale.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>
#include <wctype.h>

static void usage(FILE *out)
{
    fputs("usage: ffradio [--visualizer[=iterm2]] [--record-dir DIR] [--sink auto|sdl|portaudio] [stations.json]\n"
          "       ffradio --help | --version\n", out);
}

static bool space_character(const char *text, size_t *length)
{
    mbstate_t state = {0};
    wchar_t character;
    size_t size = mbrtowc(&character, text, MB_CUR_MAX, &state);
    *length = size == (size_t)-1 || size == (size_t)-2 || size == 0 ? 1 : size;
    return size != (size_t)-1 && size != (size_t)-2 && size != 0 && iswspace(character);
}

static char *trim(const char *value)
{
    const char *end = value;
    size_t length;
    while (*value && space_character(value, &length))
        value += length;
    for (const char *p = value; *p; p += length)
        if (!space_character(p, &length))
            end = p + length;
    if (end < value)
        end = value;
    return strndup(value, (size_t)(end - value));
}

static json_object *read_config(const char *path)
{
    uint8_t *data = NULL;
    size_t length = 0;
    int error = av_file_map(path, &data, &length, 0, NULL);
    if (error < 0) {
        char message[AV_ERROR_MAX_STRING_SIZE];
        av_strerror(error, message, sizeof(message));
        fprintf(stderr, "%s: %s\n", path, message);
        return NULL;
    }

    json_object *root = NULL;
    struct json_tokener *parser = json_tokener_new();
    if (parser && length > 0 && length < INT_MAX) {
        json_tokener_set_flags(parser, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
        root = json_tokener_parse_ex(parser, (const char *)data, (int)length);
        if (json_tokener_get_error(parser) != json_tokener_success ||
            json_tokener_get_parse_end(parser) != length) {
            json_object_put(root);
            root = NULL;
        }
    }
    if (parser)
        json_tokener_free(parser);
    av_file_unmap(data, length);
    if (!root)
        fprintf(stderr, "%s: invalid JSON or empty station file\n", path);
    return root;
}

static Station *load_stations(const char *path, size_t *count)
{
    json_object *root = read_config(path);
    if (!root)
        return NULL;
    if (!json_object_is_type(root, json_type_object) ||
        json_object_object_length(root) == 0) {
        fprintf(stderr, "%s: expected a non-empty JSON object of station names and URLs\n", path);
        json_object_put(root);
        return NULL;
    }

    Station *stations = calloc((size_t)json_object_object_length(root), sizeof(*stations));
    if (!stations) {
        perror("stations");
        json_object_put(root);
        return NULL;
    }

    bool valid = true;
    json_object_object_foreach(root, key, value) {
        char *name = trim(key);
        char *url = json_object_is_type(value, json_type_string) ?
            trim(json_object_get_string(value)) : NULL;
        if (!name || !*name || !url || !*url ||
            (size_t)json_object_get_string_len(value) != strlen(json_object_get_string(value))) {
            fprintf(stderr, "%s: invalid station name or URL for '%s'\n", path, key);
            free(name);
            free(url);
            valid = false;
            break;
        }

        size_t index = 0;
        while (index < *count && strcmp(stations[index].name, name) != 0)
            index++;
        if (index == *count) {
            stations[index].name = name;
            (*count)++;
        } else {
            free(name);
            free((void *)stations[index].url);
        }
        stations[index].url = url;
    }
    json_object_put(root);
    if (valid)
        return stations;
    for (size_t i = 0; i < *count; i++) {
        free((void *)stations[i].name);
        free((void *)stations[i].url);
    }
    free(stations);
    return NULL;
}

int main(int argc, char **argv)
{
    setlocale(LC_ALL, "");
    const char *station_path = NULL;
    const char *record_dir = "recordings";
    Sink preference = SINK_AUTO;
    VisualizerMode visualizer_mode = VISUALIZER_OFF;
    bool parse_options = true;
    for (int i = 1; i < argc; i++) {
        if (parse_options && strcmp(argv[i], "--") == 0) {
            parse_options = false;
        } else if (parse_options && (strcmp(argv[i], "--help") == 0 ||
                                     strcmp(argv[i], "-h") == 0)) {
            usage(stdout);
            return 0;
        } else if (parse_options && strcmp(argv[i], "--version") == 0) {
            puts("ffradio 2.0.0");
            return 0;
        } else if (parse_options && strcmp(argv[i], "--visualizer") == 0) {
            visualizer_mode = VISUALIZER_AUTO;
        } else if (parse_options && strcmp(argv[i], "--visualizer=iterm2") == 0) {
            visualizer_mode = VISUALIZER_ITERM;
        } else if (parse_options && strcmp(argv[i], "--record-dir") == 0 && i + 1 < argc) {
            record_dir = argv[++i];
        } else if (parse_options && strcmp(argv[i], "--sink") == 0 && i + 1 < argc) {
            const char *sink = argv[++i];
            if (strcmp(sink, "auto") == 0)
                preference = SINK_AUTO;
            else if (strcmp(sink, "sdl") == 0)
                preference = SINK_SDL;
            else if (strcmp(sink, "portaudio") == 0)
                preference = SINK_PORTAUDIO;
            else {
                fprintf(stderr, "unknown audio sink: %s\n", sink);
                return 2;
            }
        } else if (!(parse_options && argv[i][0] == '-') && !station_path) {
            station_path = argv[i];
        } else {
            usage(stderr);
            return 2;
        }
    }

    char *default_path = NULL;
    if (!station_path) {
        char *executable = realpath(argv[0], NULL);
        if (executable) {
            char *basename = strrchr(executable, '/');
            *basename = '\0';
            size_t length = strlen(executable) + sizeof("/radios.json");
            default_path = malloc(length);
            if (default_path)
                snprintf(default_path, length, "%s/radios.json", executable);
            free(executable);
        }
        station_path = default_path ? default_path : "radios.json";
    }

    size_t count = 0;
    Station *stations = load_stations(station_path, &count);
    free(default_path);
    if (!stations)
        return 1;

    av_log_set_level(getenv("FFRADIO_DEBUG") ? AV_LOG_WARNING : AV_LOG_QUIET);
    avformat_network_init();
    Player *player = player_create(record_dir, preference);
    int result = 1;
    if (player) {
        result = run_tui(player, stations, count, visualizer_mode);
        player_destroy(player);
    } else {
        fputs("could not initialize player\n", stderr);
    }
    avformat_network_deinit();
    for (size_t i = 0; i < count; i++) {
        free((void *)stations[i].name);
        free((void *)stations[i].url);
    }
    free(stations);
    return result;
}
