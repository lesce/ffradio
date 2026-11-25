CC ?= cc
PKG_CONFIG ?= pkg-config
CFLAGS ?= -O2
PACKAGES = libavformat libavcodec libavutil libswresample sdl2 json-c
SOURCES = src/main.c src/tui.c src/player.c src/visualizer.c

COMPILE = set -e; \
	packages="$(PACKAGES)"; \
	if $(PKG_CONFIG) --exists ncursesw; then packages="$$packages ncursesw"; curses=; \
	elif [ "`uname -s`" = "OpenBSD" ]; then curses=-lcurses; \
	else curses=-lncursesw; fi; \
	if $(PKG_CONFIG) --exists portaudio-2.0 && [ "`uname -s`" != "OpenBSD" ]; then \
		packages="$$packages portaudio-2.0"; audio=-DHAVE_PORTAUDIO; \
	else audio=; fi; \
	flags=`$(PKG_CONFIG) --cflags $$packages`; \
	libs=`$(PKG_CONFIG) --libs $$packages`; \
	set -x; \
	$(CC) -std=c11 -D_XOPEN_SOURCE=700 -D_XOPEN_SOURCE_EXTENDED=1 -Wall -Wextra -Wpedantic \
		$(CPPFLAGS) $(CFLAGS) $$flags $$audio -pthread

all: ffradio

ffradio: $(SOURCES) src/radio.h src/visualizer.h Makefile
	@$(COMPILE) $(SOURCES) $(LDFLAGS) $$libs $$curses -lz -lm $(LDLIBS) -o $@

player-smoke: tests/player_smoke.c src/player.c src/radio.h Makefile
	@$(COMPILE) -Isrc tests/player_smoke.c src/player.c $(LDFLAGS) $$libs $(LDLIBS) -o $@

check: ffradio player-smoke
	@set -e; \
	dir=`mktemp -d "$${TMPDIR:-/tmp}/ffradio-check.XXXXXXXX"`; \
	trap 'rm -rf "$$dir"' 0; \
	./ffradio --version; \
	ffmpeg -v error -f lavfi -i 'sine=duration=8' -c:a pcm_s16le "$$dir/input.wav"; \
	SDL_AUDIODRIVER=dummy ./player-smoke "$$dir"; \
	set -- "$$dir"/recordings/*.mka; \
	test "$$#" -eq 3; \
	for file do \
		codec=`ffprobe -v error -show_entries stream=codec_name -of csv=p=0 "$$file"`; \
		test "$$codec" = pcm_s16le; \
	done

clean:
	rm -f ffradio player-smoke
	rm -rf ffradio.dSYM player-smoke.dSYM

.PHONY: all check clean
