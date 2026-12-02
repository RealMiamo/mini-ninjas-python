#include <gum/gumlibc.h>
#include <windows.h>

typedef struct {
  guint32 magic;
  guint32 open;
  guint32 sw;
  guint32 sh;
  guint32 scroll;
  guint32 caret;
  guint32 input_len;
  guint32 num_lines;
  guint32 hwnd;
  guint32 tick;
} MNConsoleHdr;

#define INPUT_WCHARS 256
#define LINE_WCHARS 128
#define MAX_LINES 64
#define HDR_SIZE 40
#define INPUT_OFF HDR_SIZE
#define LINES_OFF (INPUT_OFF + INPUT_WCHARS * 2)

static int wlen(const wchar_t *s, int max) {
  int n = 0;
  while (n < max && s[n] != 0) n++;
  return n;
}

static HFONT g_font = NULL;

void mn_console_draw(gpointer shared) {
  MNConsoleHdr *h = (MNConsoleHdr *)shared;
  if (h->magic != 0x4D4E434C || !h->open || h->hwnd == 0 || h->sw < 64 || h->sh < 64)
    return;

  HWND hwnd = (HWND)(gsize)h->hwnd;
  HDC hdc = GetDC(hwnd);
  if (!hdc) return;

  int panel_h = (int)((guint64)h->sh * 42 / 100);
  if (panel_h < 120) panel_h = 120;
  int panel_y = (int)h->sh - panel_h;

  RECT panel = {0, panel_y, (LONG)h->sw, (LONG)h->sh};
  HBRUSH bg = CreateSolidBrush(RGB(15, 15, 18));
  FillRect(hdc, &panel, bg);
  DeleteObject(bg);

  RECT input_bg = {0, (LONG)h->sh - 32, (LONG)h->sw, (LONG)h->sh};
  HBRUSH ibg = CreateSolidBrush(RGB(8, 8, 10));
  FillRect(hdc, &input_bg, ibg);
  DeleteObject(ibg);

  HPEN pen = CreatePen(PS_SOLID, 1, RGB(40, 40, 48));
  HGDIOBJ old_pen = SelectObject(hdc, pen);
  MoveToEx(hdc, 0, panel_y, NULL);
  LineTo(hdc, (int)h->sw, panel_y);
  SelectObject(hdc, old_pen);
  DeleteObject(pen);

  if (!g_font) {
    g_font = CreateFontW(
        15, 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
        OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
        FIXED_PITCH | FF_MODERN, L"Consolas");
  }
  HGDIOBJ old_font = SelectObject(hdc, g_font);
  SetBkMode(hdc, TRANSPARENT);

  wchar_t *input = (wchar_t *)((char *)shared + INPUT_OFF);
  wchar_t *lines = (wchar_t *)((char *)shared + LINES_OFF);

  int line_h = 18;
  int input_row_y = (int)h->sh - 26;
  int history_bottom = input_row_y - 8;
  int y = panel_y + 10;
  int max_visible = (history_bottom - y) / line_h;
  if (max_visible < 1) max_visible = 1;

  guint32 start = h->scroll;
  if (h->num_lines > (guint32)max_visible &&
      h->num_lines - start > (guint32)max_visible) {
    /* keep scroll in range */
  }
  if (start + (guint32)max_visible > h->num_lines && h->num_lines > (guint32)max_visible)
    start = h->num_lines - (guint32)max_visible;

  for (guint32 i = start; i < h->num_lines; i++) {
    if (y + line_h > history_bottom) break;
    wchar_t *line = lines + i * LINE_WCHARS;
    if (line[0] == 0) continue;
    int kind = 0;
    if (line[0] == L']') kind = 1;
    else if (line[0] == L'U' && line[1] == L'n') kind = 2;
    else if (line[0] == L'U' && line[1] == L'k') kind = 2;
    if (kind == 1) SetTextColor(hdc, RGB(200, 200, 200));
    else if (kind == 2) SetTextColor(hdc, RGB(241, 76, 76));
    else SetTextColor(hdc, RGB(106, 106, 110));
    TextOutW(hdc, 14, y, line, wlen(line, LINE_WCHARS));
    y += line_h;
  }

  SetTextColor(hdc, RGB(106, 106, 110));
  TextOutW(hdc, 14, input_row_y, L"] ", 2);
  SetTextColor(hdc, RGB(232, 232, 232));
  TextOutW(hdc, 30, input_row_y, input, (int)h->input_len);

  if ((h->tick / 500) % 2 == 0) {
    int cx = 30 + (int)h->caret * 8;
    RECT cr = {cx, input_row_y, cx + 7, input_row_y + 16};
    HBRUSH cb = CreateSolidBrush(RGB(232, 232, 232));
    FillRect(hdc, &cr, cb);
    DeleteObject(cb);
  }

  SelectObject(hdc, old_font);
  ReleaseDC(hwnd, hdc);
}