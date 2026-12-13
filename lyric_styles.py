"""Lyric style engine: presets, per-style options and ASS generation.

Everything that decides how a lyric looks lives here, so the style catalogue,
the fine-tune panel (served by /api/style_specs) and the renderer all read one
spec and cannot drift apart.
"""

from __future__ import annotations

import json
import math
import re
import sys
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

import video_effects

if sys.platform == "win32":
    FONT_BOLD = "C:/Windows/Fonts/arialbd.ttf"
    FONT_REGULAR = "C:/Windows/Fonts/arial.ttf"
elif sys.platform == "darwin":
    FONT_BOLD = "/Library/Fonts/Arial Bold.ttf"
    FONT_REGULAR = "/Library/Fonts/Arial.ttf"
else:
    FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    FONT_REGULAR = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

_ROOT = Path(__file__).parent.resolve()

# ─── Frame geometry ─────────────────────────────────────────────────────────
_ASS_WIDTH = 1920
_ASS_HEIGHT = 1080
_SAFE_L, _SAFE_R = 154, 1766
_SAFE_T, _SAFE_B = 86, 994
_FIT_FLOOR = 0.6
_MAX_OPTION_BYTES = 4096


# ─── Fonts ──────────────────────────────────────────────────────────────────

_BUNDLED_FONTS = {
    "bebas neue": _ROOT / "BebasNeue-Regular.ttf",
    "anton": _ROOT / "Anton-Regular.ttf",
    "lato": _ROOT / "Lato-Bold.ttf",
    "edo": _ROOT / "edo.ttf",
    "nedo": _ROOT / "nedo.ttf",
}

_SYSTEM_FONTS = {
    "impact": (
        "C:/Windows/Fonts/impact.ttf",
        "C:/Windows/Fonts/impactbd.ttf",
        "/Library/Fonts/Impact.ttf",
        "/usr/share/fonts/truetype/msttcorefonts/Impact.ttf",
    ),
    "georgia": (
        "C:/Windows/Fonts/georgia.ttf",
        "/Library/Fonts/Georgia.ttf",
        "/usr/share/fonts/truetype/msttcorefonts/Georgia.ttf",
    ),
    "georgia italic": (
        "C:/Windows/Fonts/georgiai.ttf",
        "/Library/Fonts/Georgia Italic.ttf",
        "/usr/share/fonts/truetype/msttcorefonts/Georgia_Italic.ttf",
    ),
    "times new roman": (
        "C:/Windows/Fonts/times.ttf",
        "/Library/Fonts/Times New Roman.ttf",
    ),
    "times new roman italic": (
        "C:/Windows/Fonts/timesi.ttf",
        "/Library/Fonts/Times New Roman Italic.ttf",
    ),
    "trebuchet ms": (
        "C:/Windows/Fonts/trebuc.ttf",
        "/Library/Fonts/Trebuchet MS.ttf",
    ),
    "segoe ui": (
        "C:/Windows/Fonts/segoeui.ttf",
    ),
    "consolas": (
        "C:/Windows/Fonts/consola.ttf",
        "C:/Windows/Fonts/consolab.ttf",
    ),
}


@lru_cache(maxsize=64)
def _lyric_font_path(font_name: str, bold: bool = False, italic: bool = False) -> str:
    """Font file used to measure (and draw) lyrics for this family."""
    name = (font_name or "NEDO").strip().lower()
    if italic and name not in ("", "nedo", "arial") and f"{name} italic" in _SYSTEM_FONTS:
        name = f"{name} italic"

    bundled = _BUNDLED_FONTS.get(name)
    if bundled is not None and Path(bundled).exists():
        return str(bundled)

    for candidate in _SYSTEM_FONTS.get(name, ()):
        if Path(candidate).exists():
            return candidate

    nedo_path = _BUNDLED_FONTS.get("nedo")
    if nedo_path is not None and Path(nedo_path).exists():
        return str(nedo_path)

    fallback = FONT_BOLD if bold else FONT_REGULAR
    return fallback if Path(fallback).exists() else ""


@lru_cache(maxsize=128)
def _measure_font(font_path: str, size: int):
    try:
        return ImageFont.truetype(font_path, size) if font_path else None
    except Exception:
        return None


def _text_width(text: str, font_path: str, size: int, letter_spacing: int = 2) -> float:
    """Rendered width in ASS pixels, including the style's letter tracking."""
    width = 0.0
    font = _measure_font(font_path, size)
    if font is not None:
        try:
            width = float(font.getlength(text))
        except Exception:
            width = 0.0
    if not width:  # unknown font: fall back to bold-Arial metrics
        width = len(text) * size * 0.6
    return width + letter_spacing * len(text)


def _fit_font_size(
    text: str,
    size: int,
    font_name: str,
    bold: bool,
    max_width: float,
    letter_spacing: int = 2,
    italic: bool = False,
) -> int:
    """Largest size at most `size` that keeps `text` on one row inside `max_width`."""
    text = (text or "").strip()
    if not text or max_width <= 0:
        return size
    width = _text_width(text, _lyric_font_path(font_name, bold, italic), size, letter_spacing)
    if width <= max_width:
        return size
    scale = max(_FIT_FLOOR, (max_width / width) * 0.985)
    return max(10, int(size * scale))


# ─── ASS primitives ─────────────────────────────────────────────────────────

def seconds_to_ass(t: float) -> str:
    """Convert float seconds → ASS timestamp H:MM:SS.cc."""
    total_cs = max(0, int(round(float(t) * 100)))
    h, rem = divmod(total_cs, 360_000)
    m, rem = divmod(rem, 6_000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _ass_escape(text: str) -> str:
    """Minimal ASS special-char escaping."""
    return text.replace("{", "\\{").replace("}", "\\}")


def _hex_to_ass(hex_color: str) -> str:
    """Convert #RRGGBB (or #RGB) hex color to ASS &H00BBGGRR format."""
    h = (hex_color or "#FFFFFF").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except (ValueError, IndexError):
        r, g, b = 255, 255, 255
    return f"&H00{b:02X}{g:02X}{r:02X}"


def _ass_alpha(transparency: float) -> str:
    """ASS alpha override for a transparency percentage (0 = opaque)."""
    value = max(0, min(255, int(round(float(transparency) * 2.55))))
    return f"&H{value:02X}&"


# ─── Options ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class OptionSpec:
    """One control in the style's fine-tune panel."""

    key: str
    label: str
    kind: str = "slider"          # slider | toggle | select
    default: object = 0
    minimum: float | None = None
    maximum: float | None = None
    step: float = 1
    unit: str = ""
    choices: tuple[tuple[str, str], ...] = ()
    group: str = "Style"

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "default": self.default,
            "min": self.minimum,
            "max": self.maximum,
            "step": self.step,
            "unit": self.unit,
            "choices": [{"value": value, "label": label} for value, label in self.choices],
            "group": self.group,
        }


def _slider(key, label, default, minimum, maximum, step=1, unit="", group="Style"):
    return OptionSpec(key=key, label=label, kind="slider", default=default,
                      minimum=minimum, maximum=maximum, step=step, unit=unit, group=group)


def _toggle(key, label, default, group="Style"):
    return OptionSpec(key=key, label=label, kind="toggle", default=default, group=group)


def _select(key, label, default, choices, group="Style"):
    return OptionSpec(key=key, label=label, kind="select", default=default,
                      choices=tuple(choices), group=group)


def _shared_options(style: "LyricStyle") -> list[OptionSpec]:
    return [
        _select("effect", "Animation", "none", video_effects.CHOICES, group="Effects"),
        _slider("effect_amount", "Amount", 50, 10, 100, 5, "%", group="Effects"),
        _slider("effect_speed", "Speed", 100, 50, 200, 10, "%", group="Effects"),
        _slider("outline", "Outline", style.outline, 0, 20, 0.5, "px"),
        _slider("shadow", "Shadow", style.shadow, 0, 20, 0.5, "px"),
        _slider("tracking", "Letter spacing", style.tracking, 0, 8, 1, "px"),
        _toggle("uppercase", "Uppercase", style.uppercase),
        _toggle("karaoke", "Word highlight", True),
        _slider("nudge_x", "Nudge X", 0, -200, 200, 5, "px", group="Advanced"),
        _slider("nudge_y", "Nudge Y", 0, -200, 200, 5, "px", group="Advanced"),
    ]


@dataclass(frozen=True)
class LyricStyle:
    id: str
    label: str
    desc: str
    font: str
    preferred_font: str
    layout: str
    karaoke: str = "sweep"                     # block | sweep | none
    decor: tuple[str, ...] = ()
    bold: int = -1
    italic: int = 0
    scale: float = 1.0
    tracking: int = 2
    outline: float = 4
    shadow: float = 3
    alignment: int = 5
    margin_l: int = 60
    margin_r: int = 60
    margin_v: int = 0
    back: str = "&HAA000000"
    border_style: int = 1
    uppercase: bool = False
    options: tuple[OptionSpec, ...] = ()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "desc": self.desc,
            "font": self.preferred_font or self.font,
            "layout": self.layout,
            "options": [spec.to_dict() for spec in _shared_options(self)] +
                       [spec.to_dict() for spec in self.options],
        }


def _style(**kwargs) -> LyricStyle:
    return LyricStyle(**kwargs)


# Layouts a composed style can borrow; each keeps its own motion and margins.
_CUSTOM_LAYOUT_BASE = {
    "center": "classic",
    "bar": "karaoke_bar",
    "cinematic": "cinematic",
    "minimal": "minimal",
    "kinetic": "bold",
    "two": "two_line",
    "teleprompter": "full_lyrics",
    "stack": "stacked",
    "word": "word_pop",
    "neon": "neon",
    "quote": "quote",
    "vhs": "vhs",
}


def _compose_style(style: LyricStyle, opts: dict) -> LyricStyle:
    """Resolve the ``custom`` style into a concrete layout + decoration set.

    The composer is a normal style whose layout/decor come from its options;
    everything downstream keeps seeing one `LyricStyle`, so there is a single
    rendering path.
    """
    if style.id != "custom":
        return style

    layout = str(opts.get("layout") or "center")
    if layout not in _CUSTOM_LAYOUT_BASE:
        layout = "center"
    base = STYLE_SPECS.get(_CUSTOM_LAYOUT_BASE[layout]) or STYLE_SPECS["classic"]

    # Start from whatever that layout needs, then honour the composer toggles.
    decorative = [item for item in base.decor if item not in
                  ("letterbox", "glow", "scanlines", "chroma", "scrim", "bar")]
    if opts.get("letterbox"):
        decorative.append("letterbox")
    if float(opts.get("glow") or 0) > 0:
        decorative.append("glow")
    if float(opts.get("scanlines") or 0) > 0:
        decorative.append("scanlines")
    if float(opts.get("chroma") or 0) > 0:
        decorative.append("chroma")
    if float(opts.get("scrim") or 0) > 0:
        decorative.append("scrim")
    if layout == "bar":
        decorative.append("bar")
        if opts.get("progress", True):
            decorative.append("progress")

    karaoke = str(opts.get("karaoke_mode") or "sweep")
    if karaoke not in ("sweep", "block", "none"):
        karaoke = "sweep"

    return replace(
        style,
        layout=layout,
        karaoke=karaoke,
        decor=tuple(dict.fromkeys(decorative)),
        bold=base.bold,
        italic=base.italic,
        scale=base.scale,
        alignment=base.alignment,
        margin_l=base.margin_l,
        margin_r=base.margin_r,
        margin_v=base.margin_v,
        back=base.back,
        border_style=base.border_style,
    )


STYLE_SPECS: dict[str, LyricStyle] = {
    "classic": _style(
        id="classic", label="Classic", desc="Bold, centred, sweeping word fill",
        font="Arial", preferred_font="Arial", layout="center", karaoke="sweep",
        decor=(),
        outline=5, shadow=5, tracking=1, scale=1.0,
        options=(
            _slider("pop", "Pop-in shrink", 4, 0, 12, 1, "%"),
            _slider("pop_ms", "Pop duration", 140, 0, 300, 10, "ms"),
        ),
    ),
    "karaoke_bar": _style(
        id="karaoke_bar", label="Karaoke Bar", desc="Bottom strip with progress fill",
        font="Arial", preferred_font="Arial", layout="bar", karaoke="sweep",
        decor=("bar", "progress", "rule"),
        outline=3, shadow=0, scale=0.95, tracking=1, back="&HCC000000",
        options=(
            _slider("bar_opacity", "Bar opacity", 82, 0, 100, 2, "%"),
            _slider("bar_height", "Bar height", 170, 90, 190, 5, "px"),
            _toggle("progress", "Progress rule", True),
            _slider("unsung_dim", "Unsung dim", 45, 0, 60, 5, "%"),
        ),
    ),
    "cinematic": _style(
        id="cinematic", label="Cinematic", desc="Letterboxed, serif, slow drift",
        font="Georgia", preferred_font="Georgia", layout="cinematic", karaoke="none",
        decor=("letterbox",),
        bold=0, italic=1, outline=0, shadow=12, scale=1.0, tracking=3, back="&H99000000",
        options=(
            _toggle("letterbox", "Letterbox bars", True),
            _slider("bar_height", "Bar height", 90, 60, 140, 5, "px"),
            _slider("drift", "Drift", 12, 0, 40, 2, "px"),
            _toggle("blur_in", "Blur in", True),
        ),
    ),
    "minimal": _style(
        id="minimal", label="Minimal", desc="Small tracked text with hairline rule",
        font="Lato", preferred_font="Lato", layout="minimal", karaoke="block",
        decor=("rule",),
        bold=0, outline=0, shadow=2, scale=0.6, tracking=3, back="&H88000000",
        options=(
            _toggle("rule", "Hairline rule", True),
            _select("position", "Position", "bottom", (("bottom", "Bottom"), ("centre", "Centre"))),
        ),
    ),
    "bold": _style(
        id="bold", label="Bold Pop", desc="Kinetic per-word pop, heavy outline",
        font="Anton", preferred_font="Anton", layout="kinetic", karaoke="none",
        outline=7, shadow=0, scale=1.0, tracking=1,
        options=(
            _slider("pop_scale", "Pop scale", 118, 100, 130, 1, "%"),
            _slider("slide", "Slide", 18, 0, 40, 2, "px"),
            _toggle("per_word", "Per word", True),
        ),
    ),
    "neon": _style(
        id="neon", label="Neon Glow", desc="Triple-layer halo with a breathing pulse",
        font="Arial", preferred_font="Arial", layout="neon", karaoke="sweep",
        decor=("glow",),
        outline=0, shadow=0, scale=1.0, tracking=2,
        options=(
            _slider("glow", "Glow radius", 20, 0, 40, 2, "px"),
            _toggle("pulse", "Pulse", True),
            _select("glow_color", "Glow colour", "accent",
                    (("accent", "Active colour"), ("white", "White"))),
            _slider("glow_alpha", "Glow strength", 60, 20, 90, 5, "%"),
        ),
    ),
    "two_line": _style(
        id="two_line", label="Two-Line", desc="Current line plus the next, dimmed",
        font="Arial", preferred_font="Arial", layout="two", karaoke="sweep",
        outline=3, shadow=2, scale=0.9, tracking=1,
        options=(
            _slider("next_opacity", "Next-line opacity", 40, 20, 100, 5, "%"),
            _slider("gap", "Row gap", 84, 60, 160, 4, "px"),
            _slider("current_scale", "Current scale", 100, 70, 120, 5, "%"),
        ),
    ),
    "full_lyrics": _style(
        id="full_lyrics", label="Full Lyrics", desc="Rolling teleprompter with a focus rule",
        font="Arial", preferred_font="Arial", layout="teleprompter", karaoke="sweep",
        decor=("rule",),
        bold=0, outline=2, shadow=2, scale=0.62, tracking=1,
        options=(
            _select("rows", "Visible rows", "5", (("3", "3 rows"), ("5", "5 rows"), ("7", "7 rows"))),
            _select("ladder", "Fade ladder", "soft",
                    (("soft", "Soft"), ("strong", "Strong"))),
            _toggle("rule", "Accent rule", True),
        ),
    ),
    "word_pop": _style(
        id="word_pop", label="Word Pop", desc="One word at a time, quick scale-in",
        font="Bebas Neue", preferred_font="Bebas Neue", layout="word", karaoke="none",
        outline=5, shadow=0, scale=1.5, tracking=2, uppercase=True,
        options=(
            _select("hold", "Word behaviour", "single",
                    (("single", "One at a time"), ("accumulate", "Build the line"))),
            _slider("in_ms", "Entry speed", 60, 0, 200, 10, "ms"),
        ),
    ),
    "stacked": _style(
        id="stacked", label="Stacked", desc="Left column, past lines fading back",
        font="Lato", preferred_font="Lato", layout="stack", karaoke="sweep",
        outline=2, shadow=2, scale=0.8, tracking=1,
        options=(
            _slider("rows", "Visible rows", 3, 2, 4, 1, "rows"),
            _slider("past_fade", "Past-line fade", 70, 0, 100, 5, "%"),
            _select("align", "Alignment", "left", (("left", "Left"), ("centre", "Centre"))),
        ),
    ),
    "quote": _style(
        id="quote", label="Quote Card", desc="Serif italic between two rules",
        font="Georgia", preferred_font="Georgia", layout="quote", karaoke="none",
        decor=("rule", "scrim"),
        bold=0, italic=1, outline=0, shadow=6, scale=0.9, tracking=2, back="&H99000000",
        options=(
            _toggle("rules", "Rules", True),
            _slider("scrim", "Scrim", 45, 0, 80, 5, "%"),
            _toggle("italic", "Italic", True),
        ),
    ),
    "custom": _style(
        id="custom", label="Custom", desc="Compose layout, motion and decoration",
        font="Arial", preferred_font="Arial", layout="center", karaoke="sweep",
        decor=(), outline=4, shadow=4, tracking=1, scale=1.0,
        options=(
            _select("layout", "Layout", "center", [
                ("center", "Centred"), ("bar", "Karaoke bar"),
                ("cinematic", "Cinematic"), ("minimal", "Minimal"),
                ("kinetic", "Bold pop"), ("two", "Two lines"),
                ("teleprompter", "Teleprompter"), ("stack", "Stacked"),
                ("word", "One word"), ("neon", "Neon"),
                ("quote", "Quote"), ("vhs", "VHS"),
            ], group="Compose"),
            _select("karaoke_mode", "Karaoke fill", "sweep", [
                ("sweep", "Sweep fill"), ("block", "Block fill"),
                ("none", "No fill"),
            ], group="Compose"),
            _toggle("letterbox", "Letterbox", False, group="Decoration"),
            _slider("glow", "Glow", 0, 0, 40, 1, "px", group="Decoration"),
            _slider("glow_alpha", "Glow strength", 70, 0, 100, 5, "%", group="Decoration"),
            _slider("scanlines", "Scanlines", 0, 0, 80, 5, "%", group="Decoration"),
            _slider("chroma", "Chromatic aberration", 0, 0, 8, 1, "px", group="Decoration"),
            _slider("scrim", "Dark scrim", 0, 0, 60, 5, "%", group="Decoration"),
            _slider("bar_height", "Bar height", 170, 90, 190, 5, "px", group="Bar"),
            _slider("bar_opacity", "Bar opacity", 82, 0, 100, 2, "%", group="Bar"),
            _slider("unsung_dim", "Unsung dim", 45, 0, 60, 5, "%", group="Bar"),
            _toggle("progress", "Progress rule", True, group="Bar"),
        ),
    ),
    "vhs": _style(
        id="vhs", label="VHS", desc="Chromatic split and scanlines",
        font="Consolas", preferred_font="Consolas", layout="vhs", karaoke="block",
        decor=("chroma", "scanlines"),
        outline=4, shadow=2, scale=1.0, tracking=2,
        options=(
            _slider("chroma", "Chroma offset", 3, 0, 8, 1, "px"),
            _slider("scanlines", "Scanlines", 45, 0, 100, 5, "%"),
            _slider("jitter", "Jitter", 2, 0, 6, 1, "px"),
        ),
    ),
}

# Older code and tools refer to the preset table by this name.
_LYRIC_STYLES = STYLE_SPECS


def _option_specs(style: LyricStyle) -> list[OptionSpec]:
    return [*_shared_options(style), *style.options]


def default_style_options(style_id: str) -> dict:
    style = STYLE_SPECS.get(style_id) or STYLE_SPECS["classic"]
    return {spec.key: spec.default for spec in _option_specs(style)}


def _coerce_option(spec: OptionSpec, value):
    if spec.kind == "toggle":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("1", "true", "yes", "on"):
                return True
            if text in ("0", "false", "no", "off", ""):
                return False
        if isinstance(value, (int, float)):
            return bool(value)
        return spec.default

    if spec.kind == "select":
        text = str(value) if value is not None else ""
        return text if text in {choice[0] for choice in spec.choices} else spec.default

    try:
        number = float(value)
    except (TypeError, ValueError):
        return spec.default
    if not math.isfinite(number):
        return spec.default
    if spec.minimum is not None:
        number = max(float(spec.minimum), number)
    if spec.maximum is not None:
        number = min(float(spec.maximum), number)
    if isinstance(spec.default, int) and float(spec.step).is_integer():
        return int(round(number))
    return round(number, 2)


def sanitize_style_options(style_id: str, raw) -> dict:
    """Clamp client-provided tweaks onto the style's own option set.

    Unknown keys are dropped and anything malformed falls back to the default,
    so a bad payload can never reach the renderer.
    """
    style = STYLE_SPECS.get(style_id) or STYLE_SPECS["classic"]
    data = raw if isinstance(raw, dict) else {}
    return {
        spec.key: _coerce_option(spec, data.get(spec.key, spec.default))
        for spec in _option_specs(style)
    }


def parse_style_options(style_id: str, raw) -> dict:
    """Parse a form/JSON value into sanitized options, raising ValueError."""
    if raw is None or (isinstance(raw, (str, bytes, bytearray)) and not raw.strip()):
        return default_style_options(style_id)
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        if len(raw.encode("utf-8")) > _MAX_OPTION_BYTES:
            raise ValueError("Style options are too large.")
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("Style options must be valid JSON.") from exc
    if raw is None:
        return default_style_options(style_id)
    if not isinstance(raw, dict):
        raise ValueError("Style options must be a JSON object.")
    return sanitize_style_options(style_id, raw)


def style_specs_payload() -> dict:
    """JSON payload for /api/style_specs (cards + fine-tune panel)."""
    return {"styles": [style.to_dict() for style in STYLE_SPECS.values()]}


# ─── Karaoke helpers ────────────────────────────────────────────────────────

def _karaoke_units(words: list, text: str) -> list[dict] | None:
    """Group aligned tokens back onto the words exactly as they are written.

    Aligners split hyphenated words ("After-party" becomes "After", "party")
    and may strip punctuation. Karaoke must display the original line, so this
    consumes one or more aligned tokens for each written word. It returns None
    when the token stream no longer spells the line, for example after the
    editor rewrites it.
    """
    def _norm(value: str) -> str:
        return re.sub(r"[\W_]+", "", str(value or ""), flags=re.UNICODE).lower()

    tokens = str(text or "").split()
    if not words or not tokens:
        return None

    units: list[dict] = []
    word_index = 0
    for token in tokens:
        target = _norm(token)
        if not target:
            if units:
                units[-1]["text"] += token
            continue
        if word_index >= len(words):
            return None

        accumulated = ""
        start = words[word_index].get("start")
        end = words[word_index].get("end")
        consumed = 0
        while word_index < len(words):
            part = words[word_index]
            accumulated += _norm(part.get("text", ""))
            end = part.get("end", end)
            word_index += 1
            consumed += 1
            if accumulated == target:
                break
            if len(accumulated) >= len(target):
                return None

        if not consumed or accumulated != target or start is None or end is None:
            return None
        units.append({"text": token, "start": start, "end": end})

    return units if word_index == len(words) else None


def _clean_word_timings(item: dict) -> dict:
    """Repair word timings that would make karaoke jump or stall."""
    words = item.get("words") or []
    if len(words) < 2:
        return item
    try:
        line_start = float(item["start"])
        line_end = float(item["end"])
    except (KeyError, TypeError, ValueError):
        return item
    if not (math.isfinite(line_start) and math.isfinite(line_end)) or line_end <= line_start:
        return item

    cleaned: list[dict] = []
    previous_start = line_start
    changed = False
    for word in words:
        try:
            start = float(word["start"])
            end = float(word["end"])
        except (KeyError, TypeError, ValueError):
            return item
        if not (math.isfinite(start) and math.isfinite(end)):
            return item

        start = min(max(start, line_start), line_end)
        if start < previous_start:
            start = previous_start
            changed = True
        if start > previous_start:
            previous_start = start
        end = min(max(end, start + 0.05), line_end)
        cleaned.append({**word, "start": round(start, 3), "end": round(end, 3)})

    for current, following in zip(cleaned, cleaned[1:]):
        if current["end"] > following["start"]:
            current["end"] = following["start"]
            changed = True

    starts = [word["start"] for word in cleaned]
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
    if not gaps or max(gaps) <= max(2.0, (line_end - line_start) * 0.5):
        return {**item, "words": cleaned} if changed else item

    clusters: list[tuple[int, int]] = []
    cluster_start = 0
    for index, gap in enumerate(gaps, start=1):
        if gap > 1.5:
            clusters.append((cluster_start, index))
            cluster_start = index
    clusters.append((cluster_start, len(cleaned)))
    first, last = max(clusters, key=lambda pair: (pair[1] - pair[0], -pair[0]))

    if last - first >= 2:
        target_start = cleaned[first]["start"]
        cluster_gaps = sorted(gaps[first:last - 1])
        tail = cluster_gaps[len(cluster_gaps) // 2] if cluster_gaps else 0.2
        target_end = min(line_end, cleaned[last - 1]["start"] + max(0.1, tail))
    else:
        target_start, target_end = line_start, line_end
    if target_end <= target_start:
        target_start, target_end = line_start, line_end

    step = (target_end - target_start) / len(cleaned)
    for index, word in enumerate(cleaned):
        word["start"] = round(target_start + index * step, 3)
        word["end"] = round(target_start + (index + 1) * step, 3)
    changed = True

    if not changed:
        return item
    return {
        **item,
        "start": round(target_start, 3),
        "end": round(target_end, 3),
        "words": cleaned,
    }


def _shift_position_tags(dialogue: str, dx: int, dy: int) -> str:
    """Move every \\pos()/\\move() in one dialogue line by (dx, dy) pixels."""
    if not dx and not dy:
        return dialogue

    def shift_pos(match):
        return f"\\pos({int(match.group(1)) + dx},{int(match.group(2)) + dy})"

    def shift_move(match):
        x1 = int(match.group(1)) + dx
        y1 = int(match.group(2)) + dy
        x2 = int(match.group(3)) + dx
        y2 = int(match.group(4)) + dy
        return f"\\move({x1},{y1},{x2},{y2}{match.group(5)})"

    dialogue = re.sub(r"\\pos\((-?\d+),(-?\d+)\)", shift_pos, dialogue)
    return re.sub(
        r"\\move\((-?\d+),(-?\d+),(-?\d+),(-?\d+)((?:,-?\d+)*)\)",
        shift_move,
        dialogue,
    )


# ─── ASS generation ─────────────────────────────────────────────────────────

def _rect(x: float, y: float, width: float, height: float,
          colour: str, transparency: float) -> str:
    """A filled rectangle drawn with ASS vector graphics."""
    return (
        f"{{\\an7\\pos({int(round(x))},{int(round(y))})\\p1\\bord0\\shad0"
        f"\\1c{colour}\\1a{_ass_alpha(transparency)}}}"
        f"m 0 0 l {int(round(width))} 0 l {int(round(width))} {int(round(height))}"
        f" l 0 {int(round(height))}{{\\p0}}"
    )


def generate_ass(
    timed_lyrics: list[dict],
    title: str = "",
    artist: str = "",
    total_duration: float = 0,
    font_name: str = "NEDO",
    font_size: int = 90,
    word_highlight: bool = True,
    active_color: str = "#FFFFFF",
    upcoming_color: str = "#FF0000",
    sung_color: str = "#FFFFFF",
    lyric_style: str = "classic",
    style_options: dict | str | None = None,
) -> str:
    """Build an ASS subtitle file string for one style and its tweaks."""
    style = STYLE_SPECS.get(lyric_style) or STYLE_SPECS["classic"]
    opts = sanitize_style_options(style.id, style_options)
    style = _compose_style(style, opts)
    # The name sits in a comma-separated ASS header line.
    font_family = re.sub(r"[{},\r\n]", "", font_name or "").strip() or style.preferred_font or "NEDO"

    size = max(10, int(round(font_size * style.scale)))
    primary = _hex_to_ass(active_color)
    second = _hex_to_ass(upcoming_color)
    sung = _hex_to_ass(sung_color)
    outline = float(opts["outline"])
    shadow = float(opts["shadow"])
    tracking = int(opts["tracking"])
    spacing = max(70, int(size * 1.35))
    safe_width = max(
        200.0,
        _ASS_WIDTH - style.margin_l - style.margin_r
        - 2 * max(0.0, outline) - max(0.0, shadow) - 24,
    )
    multi_row = style.layout in ("two", "teleprompter", "stack", "kinetic", "word")
    wrap_style = 2 if multi_row else 0

    upper = bool(opts["uppercase"])
    karaoke_on = bool(opts["karaoke"]) and bool(word_highlight) and style.karaoke != "none"
    karaoke_tag = "kf" if style.karaoke == "sweep" else "k"

    cx = _SAFE_L + (_SAFE_R - _SAFE_L) / 2 + float(opts["nudge_x"])
    nudge_y = float(opts["nudge_y"])

    def clamp_y(y: float) -> float:
        return max(_SAFE_T + 20, min(_SAFE_B - 20, y))

    def clamp_x(x: float) -> float:
        return max(_SAFE_L, min(_SAFE_R, x))

    def fit(text: str, row_size: int | None = None) -> str:
        if not multi_row:
            return ""
        row_size = row_size or size
        fitted = _fit_font_size(
            text, row_size, font_family, bool(style.bold), safe_width,
            tracking, bool(style.italic),
        )
        return f"{{\\fs{fitted}}}" if fitted != row_size else ""

    def text_width(text: str, row_size: int | None = None) -> float:
        return _text_width(
            text, _lyric_font_path(font_family, bool(style.bold), bool(style.italic)),
            row_size or size, tracking,
        )

    def karaoke_body(units: list[dict], line_start: float, line_end: float) -> str:
        built = ""
        current = float(line_start)
        end = max(float(line_start), float(line_end))
        for index, unit in enumerate(units):
            unit_start = min(max(float(unit["start"]), current), end)
            if index + 1 < len(units):
                next_start = min(max(float(units[index + 1]["start"]), unit_start), end)
            else:
                next_start = end
            if unit_start > current:
                gap = int(round((unit_start - current) * 100))
                if gap > 0:
                    built += f"{{\\{karaoke_tag}{gap}}}"
            duration = max(0, int(round((next_start - unit_start) * 100)))
            built += f"{{\\{karaoke_tag}{duration}}}{_ass_escape(unit['text'])} "
            current = next_start
        return built.strip()

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {_ASS_WIDTH}
PlayResY: {_ASS_HEIGHT}
WrapStyle: {wrap_style}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_family},{size},{primary},{second},&H00000000,{style.back},{style.bold},{style.italic},0,0,100,100,{tracking},0,{style.border_style},{outline:g},{shadow:g},{style.alignment},{style.margin_l},{style.margin_r},{style.margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    # A line break inside the text would cut the Dialogue line in half.
    items = [
        _clean_word_timings({**item, "text": " ".join(str(item.get("text", "") or "").split())})
        for item in timed_lyrics
    ]
    if not items:
        return header

    song_end = float(total_duration or 0)
    if song_end <= 0:
        song_end = max(float(item.get("end", 0) or 0) for item in items)

    text_events: list[str] = []
    decor_events: list[str] = []

    def event(bucket: list[str], layer: int, start: float, end: float, body: str) -> None:
        bucket.append(
            f"Dialogue: {layer},{seconds_to_ass(start)},{seconds_to_ass(end)},"
            f"Default,,0,0,0,,{body}"
        )

    # ── Whole-video decorations ─────────────────────────────────────────────
    if "letterbox" in style.decor and opts.get("letterbox", True):
        bar_h = int(opts.get("bar_height", 90))
        event(decor_events, 0, 0, song_end, _rect(0, 0, _ASS_WIDTH, bar_h, "&H00000000", 0))
        event(decor_events, 0, 0, song_end,
              _rect(0, _ASS_HEIGHT - bar_h, _ASS_WIDTH, bar_h, "&H00000000", 0))

    if "bar" in style.decor:
        bar_h = int(opts.get("bar_height", 170))
        top = _ASS_HEIGHT - bar_h
        opacity = float(opts.get("bar_opacity", 82))
        event(decor_events, 0, 0, song_end,
              _rect(0, top, _ASS_WIDTH, bar_h, "&H00000000", 100 - opacity))
        event(decor_events, 0, 0, song_end, _rect(0, top, _ASS_WIDTH, 3, primary, 25))

    if "scanlines" in style.decor:
        strength = float(opts.get("scanlines", 45))
        step = _ASS_HEIGHT // 8
        for band in range(8):
            event(decor_events, 3, 0, song_end,
                  _rect(0, band * step, _ASS_WIDTH, 3, "&H00000000", 100 - strength))

    if "scrim" in style.decor and float(opts.get("scrim", 0)) > 0:
        event(decor_events, 0, 0, song_end,
              _rect(0, 0, _ASS_WIDTH, _ASS_HEIGHT, "&H00000000", float(opts["scrim"])))

    # ── Per-line events ─────────────────────────────────────────────────────
    for index, item in enumerate(items):
        start = float(item.get("start", 0) or 0)
        karaoke_end = float(item.get("end", start) or start)
        end = karaoke_end
        if style.layout in ("two", "teleprompter", "stack") and index + 1 < len(items):
            next_start = float(items[index + 1].get("start", end) or end)
            if next_start > end:
                end = next_start

        raw_text = str(item.get("text", "") or "")
        display_all = raw_text.upper() if upper else raw_text
        units = None
        if item.get("words") and (karaoke_on or style.layout in ("kinetic", "word")):
            units = _karaoke_units(item["words"], raw_text)
            if units is not None and upper:
                units = [dict(unit, text=str(unit["text"]).upper()) for unit in units]

        # Karaoke colouring only applies where the style asks for it; the
        # per-word layouts still need the units for their own events.
        if units and karaoke_on:
            body = karaoke_body(units, start, karaoke_end)
            display = " ".join(unit["text"] for unit in units)
        else:
            body = _ass_escape(display_all)
            display = display_all

        line_fit = fit(display)
        is_first = index == 0
        is_last = index == len(items) - 1
        first_event = len(text_events)
        layer = 1

        # ── Layouts ────────────────────────────────────────────────────────
        if style.layout == "center":
            pop = float(opts.get("pop", 0))
            pop_ms = int(opts.get("pop_ms", 140))
            motion = ""
            if pop > 0 and pop_ms > 0:
                pct = 100.0 - min(40.0, pop)
                motion = f"\\fscx{pct:g}\\fscy{pct:g}\\t(0,{pop_ms},\\fscx100\\fscy100)"
            fade = "\\fad(180,0)" if is_first else ("\\fad(0,320)" if is_last else "")
            y = clamp_y(540 + nudge_y)
            event(text_events, 1, start, end,
                  f"{{{_pos(cx, y)}{motion}{fade}}}{line_fit}{body}")

        elif style.layout == "bar":
            bar_h = int(opts.get("bar_height", 170))
            text_y = clamp_y(_ASS_HEIGHT - bar_h * 0.48 + nudge_y)
            dim = float(opts.get("unsung_dim", 45))
            unsung = f"\\2a{_ass_alpha(dim)}" if dim > 0 else ""
            if is_first:
                tags = f"\\move({int(cx)},{int(text_y) + 130},{int(cx)},{int(text_y)},0,350)"
            elif is_last:
                tags = f"{_pos(cx, text_y)}\\fad(0,250)"
            else:
                tags = _pos(cx, text_y)
            event(text_events, 2, start, end, f"{{{tags}{unsung}}}{line_fit}{body}")

            if "progress" in style.decor and opts.get("progress", True) and units:
                total_w = max(1.0, text_width(display))
                left = clamp_x(cx - total_w / 2)
                cursor = 0.0
                for unit_index, unit in enumerate(units):
                    unit_w = _text_width(
                        unit["text"] + (" " if unit_index + 1 < len(units) else ""),
                        _lyric_font_path(font_family, bool(style.bold), bool(style.italic)),
                        size, tracking,
                    )
                    unit_start = float(unit["start"])
                    event(decor_events, 1, unit_start, end,
                          _rect(left + cursor, _ASS_HEIGHT - bar_h + bar_h * 0.86,
                                max(2.0, unit_w), 4, primary, 15))
                    cursor += unit_w

        elif style.layout == "cinematic":
            drift = float(opts.get("drift", 12))
            blur_in = bool(opts.get("blur_in", True))
            y = clamp_y(540 + nudge_y)
            motion = f"\\move({int(cx)},{int(clamp_y(y + drift))},{int(cx)},{int(y)},0,6000)"
            if blur_in:
                motion += "\\blur6\\t(0,600,\\blur0)"
            fade = "\\fad(700,650)" if is_first else ("\\fad(450,1000)" if is_last else "\\fad(450,650)")
            event(text_events, 1, start, end, f"{{{motion}{fade}}}{line_fit}{body}")

        elif style.layout == "minimal":
            centre = str(opts.get("position", "bottom")) == "centre"
            y = clamp_y((540 if centre else 900) + nudge_y)
            fade = "\\fad(700,500)" if is_first else ("\\fad(400,1000)" if is_last else "\\fad(400,650)")
            event(text_events, 1, start, end, f"{{{_pos(cx, y)}{fade}}}{line_fit}{body}")
            if opts.get("rule", True):
                rule_w = min(safe_width, text_width(display) + 36)
                event(decor_events, 0, start, end,
                      _rect(cx - rule_w / 2, y + size * 0.78, rule_w, 2, primary, 55))

        elif style.layout == "kinetic":
            pop = max(100.0, float(opts.get("pop_scale", 118))) / 100
            slide = int(opts.get("slide", 18))
            y = clamp_y(540 + nudge_y)

            def pop_tags() -> str:
                tags = (f"\\fscx{int(round(pop * 100))}\\fscy{int(round(pop * 100))}"
                        f"\\t(0,80,\\fscx100\\fscy100)")
                if slide:
                    tags += f"\\move({int(cx) + slide},{int(y)},{int(cx)},{int(y)},0,80)"
                else:
                    tags += _pos(cx, y)
                return tags

            if opts.get("per_word", True) and units:
                for unit_index, unit in enumerate(units):
                    unit_start = float(unit["start"])
                    unit_end = (float(units[unit_index + 1]["start"])
                                if unit_index + 1 < len(units) else karaoke_end)
                    if unit_end <= unit_start:
                        unit_end = karaoke_end
                    shown = " ".join(u["text"] for u in units[:unit_index + 1])
                    event(text_events, 1, unit_start, unit_end,
                          f"{{{pop_tags()}}}{fit(shown)}{_ass_escape(shown)}")
            else:
                event(text_events, 1, start, end,
                      f"{{{pop_tags()}}}{line_fit}{body}")

        elif style.layout == "neon":
            glow = float(opts.get("glow", 20))
            pulse = bool(opts.get("pulse", True))
            # "Accent" is the upcoming colour: it is the palette colour the
            # user picks for unsung words, so the halo matches the video.
            glow_colour = second if opts.get("glow_color", "accent") == "accent" else "&H00FFFFFF"
            strength = float(opts.get("glow_alpha", 60))
            y = clamp_y(540 + nudge_y)
            fade = "\\fad(500,600)" if is_first else ("\\fad(350,800)" if is_last else "\\fad(350,550)")

            if glow > 0:
                outer = (f"\\blur{glow:g}\\1c{glow_colour}\\1a{_ass_alpha(100 - strength)}"
                         + (f"\\t(0,900,\\blur{glow + 6:g})\\t(900,1800,\\blur{glow:g})"
                            if pulse else ""))
                event(text_events, 0, start, end,
                      f"{{{_pos(cx, y)}{outer}{fade}}}{line_fit}{_ass_escape(display)}")
                inner = (f"\\blur{max(1.0, glow * 0.4):g}\\1c{glow_colour}"
                         f"\\1a{_ass_alpha(100 - min(95.0, strength + 20))}")
                event(text_events, 0, start, end,
                      f"{{{_pos(cx, y)}{inner}{fade}}}{line_fit}{_ass_escape(display)}")

            event(text_events, 1, start, end,
                  f"{{{_pos(cx, y)}{fade}}}{line_fit}{body}")

        elif style.layout == "two":
            gap = int(opts.get("gap", 84))
            next_alpha = _ass_alpha(100 - float(opts.get("next_opacity", 40)))
            cur_size = max(10, int(round(size * float(opts.get("current_scale", 100)) / 100)))
            cur_fit = fit(display, cur_size)
            y_cur = clamp_y(500 + nudge_y)
            if is_first:
                tags = f"{_pos(cx, y_cur)}\\fad(300,0)"
            elif is_last:
                tags = f"{_pos(cx, y_cur)}\\fad(0,450)"
            else:
                tags = (f"\\move({int(cx)},{int(y_cur) + 14},{int(cx)},{int(y_cur)},0,180)"
                        f"\\alpha&H55&\\t(0,180,\\alpha&H00&)")
            event(text_events, 1, start, end, f"{{{tags}}}{cur_fit}{body}")

            if index + 1 < len(items):
                next_item = items[index + 1]
                next_text = str(next_item.get("text", "") or "")
                if upper:
                    next_text = next_text.upper()
                y_next = clamp_y(y_cur + gap)
                event(text_events, 0, start, end,
                      f"{{{_pos(cx, y_next)}\\1c{second}\\alpha{next_alpha}}}"
                      f"{fit(next_text)}{_ass_escape(next_text)}")

        elif style.layout == "teleprompter":
            rows = int(opts.get("rows", 5) or 5)
            if rows % 2 == 0:
                rows += 1
            half = rows // 2
            strong = str(opts.get("ladder", "soft")) == "strong"
            past_alpha = _ass_alpha(62 if strong else 45)
            next_alpha = _ass_alpha(78 if strong else 62)
            far_alpha = _ass_alpha(90 if strong else 78)
            pitch = max(spacing, int(size * 1.3))
            base_y = clamp_y(540 + nudge_y)

            for offset in range(-half, half + 1):
                target = index + offset
                if target < 0 or target >= len(items):
                    continue
                row_item = items[target]
                y = clamp_y(base_y + offset * pitch)
                if offset == 0:
                    row_body = body
                    row_fit = line_fit
                    tags = f"{_pos(cx, y)}"
                    if is_first:
                        tags += "\\fad(350,0)"
                    elif is_last:
                        tags += "\\fad(0,450)"
                    event(text_events, 1, start, end, f"{{{tags}}}{row_fit}{row_body}")
                    if opts.get("rule", True):
                        event(decor_events, 0, start, end,
                              _rect(_SAFE_L - 24, y - size * 0.42, 6, size * 0.84, primary, 20))
                else:
                    row_text = str(row_item.get("text", "") or "")
                    if upper:
                        row_text = row_text.upper()
                    colour = sung if offset < 0 else second
                    alpha = past_alpha if offset < 0 else (next_alpha if offset == 1 else far_alpha)
                    event(text_events, 0, start, end,
                          f"{{{_pos(cx, y)}\\1c{colour}\\alpha{alpha}}}"
                          f"{fit(row_text)}{_ass_escape(row_text)}")

        elif style.layout == "stack":
            rows = max(2, min(4, int(opts.get("rows", 3) or 3)))
            fade_back = float(opts.get("past_fade", 70))
            left = str(opts.get("align", "left")) == "left"
            base_y = clamp_y(540 + nudge_y)
            first_idx = max(0, index - rows + 1)
            pitch = max(spacing, int(size * 1.25))

            for target in range(first_idx, index + 1):
                row_item = items[target]
                offset = target - index
                y = clamp_y(base_y + offset * pitch)
                row_text = str(row_item.get("text", "") or "")
                if upper:
                    row_text = row_text.upper()
                row_w = text_width(row_text)
                x = clamp_x(_SAFE_L + row_w / 2) if left else cx
                if target == index:
                    event(text_events, 1, start, end,
                          f"{{{_pos(x, y)}}}{line_fit}{body}")
                else:
                    alpha = _ass_alpha(fade_back)
                    event(text_events, 0, start, end,
                          f"{{{_pos(x, y)}\\alpha{alpha}}}"
                          f"{fit(row_text)}{_ass_escape(row_text)}")

        elif style.layout == "word":
            in_ms = max(1, int(opts.get("in_ms", 60)))
            hold = str(opts.get("hold", "single"))
            y = clamp_y(540 + nudge_y)
            if units:
                for unit_index, unit in enumerate(units):
                    unit_start = float(unit["start"])
                    unit_end = (float(units[unit_index + 1]["start"])
                                if unit_index + 1 < len(units) else karaoke_end)
                    if unit_end <= unit_start:
                        unit_end = karaoke_end
                    shown = (" ".join(u["text"] for u in units[:unit_index + 1])
                             if hold == "accumulate" else unit["text"])
                    tags = (f"\\fscx110\\fscy110\\t(0,{in_ms},\\fscx100\\fscy100)"
                            f"\\fad(0,60)")
                    event(text_events, 1, unit_start, unit_end,
                          f"{{{_pos(cx, y)}{tags}}}{fit(shown)}{_ass_escape(shown)}")
            else:
                event(text_events, 1, start, end,
                      f"{{{_pos(cx, y)}\\fad(120,160)}}{line_fit}{body}")

        elif style.layout == "quote":
            y = clamp_y(520 + nudge_y)
            italic = "\\i1" if opts.get("italic", True) else "\\i0"
            fade = "\\fad(600,900)" if is_last else "\\fad(600,650)"
            event(text_events, 1, start, end,
                  f"{{{_pos(cx, y)}{italic}{fade}}}{line_fit}{body}")
            if opts.get("rules", True):
                rule_w = min(safe_width, max(text_width(display) + 120, 320))
                event(decor_events, 0, start, end,
                      _rect(cx - rule_w / 2, y - size * 0.9, rule_w, 2, primary, 30))
                event(decor_events, 0, start, end,
                      _rect(cx - rule_w / 2, y + size * 0.55, rule_w, 2, primary, 30))

        elif style.layout == "vhs":
            chroma = int(opts.get("chroma", 3))
            jitter = int(opts.get("jitter", 2))
            shift = ((index * 37) % (jitter * 2 + 1)) - jitter if jitter else 0
            x = clamp_x(cx + shift)
            y = clamp_y(540 + nudge_y)
            fade = "\\fad(120,200)"
            plain = _ass_escape(display)
            if chroma > 0:
                event(text_events, 0, start, end,
                      f"{{{_pos(x - chroma, y)}\\1c&H0000FF&\\alpha&H{0x60:02X}&\\blur1{fade}}}"
                      f"{line_fit}{plain}")
                event(text_events, 0, start, end,
                      f"{{{_pos(x + chroma, y)}\\1c&HFFFF00&\\alpha&H{0x60:02X}&\\blur1{fade}}}"
                      f"{line_fit}{plain}")
            event(text_events, 1, start, end, f"{{{_pos(x, y)}{fade}}}{line_fit}{body}")

        else:  # pragma: no cover - guarded by STYLE_SPECS
            event(text_events, 1, start, end, f"{{{_pos(cx, 540)}}}{line_fit}{body}")

        # Per-segment editor offsets move text only; decorations stay put.
        dx = int(item.get("x_offset", 0) or 0)
        dy = -int(item.get("y_offset", 0) or 0)
        if dx or dy:
            text_events[first_event:] = [
                _shift_position_tags(entry, dx, dy) for entry in text_events[first_event:]
            ]

    # First in the file, so letterbox bars, scrims and lyrics are drawn over it.
    effects = video_effects.effect_events(
        str(opts["effect"]), song_end, opts["effect_amount"], opts["effect_speed"]
    )
    return "\n".join([header, *effects, *decor_events, *text_events])


def _pos(x: float, y: float) -> str:
    return f"\\pos({int(round(x))},{int(round(y))})"
