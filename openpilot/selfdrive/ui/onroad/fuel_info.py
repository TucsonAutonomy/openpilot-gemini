"""carrot: the cluster's trip computer (distance to empty, average fuel economy) and outside air temperature
in the bottom-right corner.

Normally a stacked box above the bottom border. While the navigation box takes that corner, the same values
move to one line just above it, as wide as the navigation box. Nothing is drawn when the car reports none.
"""
import math
import pyray as rl

from openpilot.system.ui.lib.text_draw import draw_text_ui_style
from openpilot.system.ui.lib.text_measure import measure_text_cached

# stacked box
BOX_LABEL_SIZE = 26
BOX_VALUE_SIZE = 55
BOX_PAD = 20
BOX_ROW_HEIGHT = 98
BOX_LABEL_GAP = 28  # between a label and its value
BOX_RADIUS = 28
BOX_RIGHT_MARGIN = 20
BOX_VALUE_TEMPLATES = {"km": "999", "km/L": "99.9", "°C": "-99"}  # by unit; keeps the box width steady as the numbers change

# one line above the navigation box
LINE_LABEL_SIZE = 34
LINE_VALUE_SIZE = 50
LINE_HEIGHT = 80
LINE_PAD = 22
LINE_GAP = 15  # above the navigation box
LINE_ITEM_GAP = 8
LINE_RADIUS = 20
SEPARATOR_WIDTH = 18  # a drawn divider: the font atlases have no box-drawing glyph and "|" sits low

UNIT_GAP = 8  # between a value and its unit
FILL = rl.Color(0, 0, 0, 90)
LABEL_COLOR = rl.Color(215, 215, 215, 255)
UNIT_COLOR = rl.Color(235, 235, 235, 255)
DIVIDER_COLOR = rl.Color(255, 255, 255, 110)
DEFAULT_BASELINE = 0.86  # bottom of the digits as a fraction of the line height
_baselines: dict[int, float] = {}


def _format_outside_temp(temp: float) -> str:
  rounded = int(math.copysign(math.floor(abs(temp) + 0.5), temp))
  return "0" if rounded == 0 else str(rounded)


def fuel_info_items(
  fuel_range: float,
  fuel_economy: float,
  outside_temp: float | None = None,
  outside_temp_valid: bool = False,
) -> list[tuple[str, str, str]]:
  """(label, value, unit) rows for what the car reports; fuel 0 or invalid temperature is skipped."""
  items = []
  if fuel_range > 0:
    items.append(("주행 가능", f"{fuel_range:.0f}", "km"))
  if fuel_economy > 0:
    items.append(("평균 연비", f"{fuel_economy:.1f}", "km/L"))
  if outside_temp_valid and outside_temp is not None and math.isfinite(outside_temp):
    items.append(("외기 온도", _format_outside_temp(outside_temp), "°C"))
  return items


def box_rect(right: float, bottom: float, content_width: float, rows: int) -> rl.Rectangle:
  width = content_width + BOX_PAD * 2
  height = BOX_ROW_HEIGHT * rows + BOX_PAD
  return rl.Rectangle(right - width, bottom - height, width, height)


def line_rect(nav_box: rl.Rectangle, content_width: float) -> rl.Rectangle:
  width = max(nav_box.width, content_width + LINE_PAD * 2)
  return rl.Rectangle(nav_box.x + nav_box.width - width, nav_box.y - LINE_GAP - LINE_HEIGHT, width, LINE_HEIGHT)


# pyray's Rectangle is a function, so "rl.Rectangle | None" cannot be evaluated: nav_box stays unannotated.
def draw_fuel_info(rect: rl.Rectangle, items: list[tuple[str, str, str]], font, nav_box, bottom: float) -> None:
  """nav_box is where the navigation box was drawn this frame, or None."""
  if not items:
    return
  if nav_box is None:
    _draw_box(rect, items, font, bottom)
  else:
    _draw_line(items, font, nav_box)


def _draw_box(rect: rl.Rectangle, items, font, bottom: float) -> None:
  def row_width(label, value, unit):
    return (_width(font, label, BOX_LABEL_SIZE) + BOX_LABEL_GAP + _width(font, value, BOX_VALUE_SIZE) +
            UNIT_GAP + _width(font, unit, BOX_LABEL_SIZE))

  content = max(max(row_width(label, value, unit), row_width(label, BOX_VALUE_TEMPLATES.get(unit, value), unit))
                for label, value, unit in items)
  box = box_rect(rect.x + rect.width - BOX_RIGHT_MARGIN, bottom, content, len(items))
  _round_box(box, BOX_RADIUS)

  left, right = box.x + BOX_PAD, box.x + box.width - BOX_PAD
  for i, (label, value, unit) in enumerate(items):
    top = box.y + BOX_PAD / 2 + BOX_ROW_HEIGHT * i
    if i:
      rl.draw_line_ex(rl.Vector2(left, top), rl.Vector2(right, top), 2.0, DIVIDER_COLOR)
    baseline = top + BOX_ROW_HEIGHT - 20
    _text(font, label, left, baseline, BOX_LABEL_SIZE, LABEL_COLOR)
    unit_width = _width(font, unit, BOX_LABEL_SIZE)
    _text(font, unit, right - unit_width, baseline, BOX_LABEL_SIZE, UNIT_COLOR)
    value_width = _width(font, value, BOX_VALUE_SIZE)
    _text(font, value, right - unit_width - UNIT_GAP - value_width, baseline, BOX_VALUE_SIZE, rl.WHITE)


def _draw_line(items, font, nav_box: rl.Rectangle) -> None:
  parts = []  # (text, size, color); text None is the divider between the two values
  for i, (label, value, unit) in enumerate(items):
    if i:
      parts.append((None, 0, LABEL_COLOR))
    parts += [(label, LINE_LABEL_SIZE, LABEL_COLOR), (value, LINE_VALUE_SIZE, rl.WHITE), (unit, LINE_LABEL_SIZE, UNIT_COLOR)]

  widths = [SEPARATOR_WIDTH if text is None else _width(font, text, size) for text, size, _ in parts]
  content = sum(widths) + LINE_ITEM_GAP * (len(parts) - 1)
  line = line_rect(nav_box, content)
  _round_box(line, LINE_RADIUS)

  x = line.x + (line.width - content) / 2
  baseline = line.y + line.height * 0.73
  for (text, size, color), width in zip(parts, widths, strict=True):
    if text is None:
      center = x + width / 2
      rl.draw_line_ex(rl.Vector2(center, line.y + line.height * 0.25), rl.Vector2(center, line.y + line.height * 0.75), 2.0, color)
    else:
      _text(font, text, x, baseline, size, color)
    x += width + LINE_ITEM_GAP


def _round_box(box: rl.Rectangle, radius: float) -> None:
  roundness = min(1.0, radius * 2 / min(box.width, box.height))
  rl.draw_rectangle_rounded(box, roundness, 12, FILL)
  rl.draw_rectangle_rounded_lines_ex(box, roundness, 12, 2.0, rl.WHITE)


def _width(font, text: str, size: int) -> float:
  return measure_text_cached(font, text, size).x


def _baseline(font) -> float:
  """Bottom of '0' as a fraction of the line height, read from the font so any atlas lines up."""
  key = id(font)
  if key not in _baselines:
    try:
      index = rl.get_glyph_index(font, ord("0"))
      _baselines[key] = (font.glyphs[index].offsetY + font.recs[index].height) / font.baseSize
    except Exception:
      _baselines[key] = DEFAULT_BASELINE
  return _baselines[key]


def _text(font, text: str, left: float, baseline: float, size: int, color: rl.Color) -> None:
  top = baseline - _baseline(font) * measure_text_cached(font, text, size).y
  draw_text_ui_style(text, left, top, size, color, font=font, border_width=2.0, shadow_offset=4.0,
                     align="left_top", y_offset=0.0)
