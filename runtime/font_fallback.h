// Free fallback fonts for the nn::pl shared fonts (font_fallback.c). Standard C only, no runtime headers, so the file
// compiles on its own for tests/test_font_fallback.py.
#pragma once
#include <stddef.h>
#include <stdint.h>

#define OV_SHARED_FONT_TYPES 6

// The fallback font file for shared font type 0..5, NULL for another type.
const char *ov_fallback_font_file(int type);
// The 8-byte header pl writes in front of a decoded font of size bytes.
void ov_pl_font_header(uint8_t head[8], uint32_t size);
// Reads <dir>/<fallback file of type> into alloc(size + 8) as pl hands a font out: the header, then the font. Returns the
// font size and sets *out, or 0 (and *out NULL) when the file is missing, too big or not a TrueType/OpenType font.
// path receives the file name tried.
uint64_t ov_fallback_font_load(const char *dir, int type, void *(*alloc)(uint64_t), uint8_t **out, char *path,
                               size_t path_len);
