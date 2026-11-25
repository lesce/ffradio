#ifndef FFRADIO_VISUALIZER_H
#define FFRADIO_VISUALIZER_H

#include <stdbool.h>

typedef struct Visualizer Visualizer;

Visualizer *visualizer_open(bool force_iterm);
bool visualizer_ready(Visualizer *visualizer);
void visualizer_update(Visualizer *visualizer, bool playing, bool skull, int rows, int cols,
                       int cursor_row, int cursor_col);
void visualizer_close(Visualizer *visualizer);

#endif
