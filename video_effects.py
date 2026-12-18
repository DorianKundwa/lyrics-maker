"""Animated overlays (snow, rain, particles, ...) drawn as ASS vector shapes.

The effects are ordinary subtitle events, so they are burned in by the same
FFmpeg pass as the lyrics: no extra video inputs, and every path that renders
lyrics (first render, re-render, restyle, style preview) gets them for free.

Each effect keeps a fixed number of particles on screen. A particle is a chain
of short lives; each life is one event that moves it across part of the frame.
"""
from __future__ import annotations

import math
import random

WIDTH, HEIGHT = 1920, 1080
MAX_EVENTS = 40_000   # a very long song with heavy rain must not explode

_KAPPA = 0.5523       # cubic Bezier constant for a quarter circle


# ─── Shapes (ASS drawing commands, centred on 0,0) ──────────────────────────

def _circle(r: float) -> str:
    k = r * _KAPPA
    r, k = round(r), round(k)
    return (f"m 0 {-r} b {k} {-r} {r} {-k} {r} 0 b {r} {k} {k} {r} 0 {r} "
            f"b {-k} {r} {-r} {k} {-r} 0 b {-r} {-k} {-k} {-r} 0 {-r}")


def _rect(w: float, h: float) -> str:
    x, y = round(w / 2), round(h / 2)
    return f"m {-x} {-y} l {x} {-y} {x} {y} {-x} {y}"


def _star(r: float) -> str:
    r = round(r)
    i = max(1, round(r * 0.22))
    return f"m 0 {-r} l {i} {-i} {r} 0 {i} {i} 0 {r} {-i} {i} {-r} 0 {-i} {-i}"


def _heart(r: float) -> str:
    a, b, c = round(r), round(r * 0.55), round(r * 1.3)
    return (f"m 0 {-b} b {b} {-c} {c} {-b} {a} 0 b {b} {b} {b // 2} {b} 0 {a} "
            f"b {-b // 2} {b} {-b} {b} {-a} 0 b {-c} {-b} {-b} {-c} 0 {-b}")


def _petal(r: float) -> str:
    a, b = round(r), round(r * 0.6)
    return f"m {-a} 0 b {-b} {-b} {b} {-b} {a} 0 b {b} {b} {-b} {b} {-a} 0"


# ─── Effects ────────────────────────────────────────────────────────────────
# Colours are ASS &HBBGGRR&. `count` is the number on screen at amount 50.

def _fall(rng, seconds, drift):
    x = rng.uniform(-60, WIDTH + 60)
    return (x, -30, x + rng.uniform(-drift, drift), HEIGHT + 30, seconds)


def _rise(rng, seconds, drift):
    x = rng.uniform(0, WIDTH)
    return (x, HEIGHT + 30, x + rng.uniform(-drift, drift), -30, seconds)


def _wander(rng, seconds, reach):
    x, y = rng.uniform(0, WIDTH), rng.uniform(0, HEIGHT)
    return (x, y, x + rng.uniform(-reach, reach), y + rng.uniform(-reach, reach), seconds)


def _snow(rng):
    r = rng.uniform(2.5, 8)
    path = _fall(rng, rng.uniform(16, 24) - r, 160)
    return path, _circle(r), f"\\1c&HFFFFFF&\\1a&H{rng.randint(10, 90):02X}&\\blur1", ""


def _rain(rng):
    x = rng.uniform(-200, WIDTH + 100)
    path = (x, -60, x + 170, HEIGHT + 60, rng.uniform(0.7, 1.1))
    tags = f"\\1c&HFFE6D2&\\1a&H{rng.randint(50, 110):02X}&\\frz9"
    return path, _rect(3, rng.uniform(30, 56)), tags, ""


def _particles(rng):
    path = _wander(rng, rng.uniform(4, 9), 170)
    tags = f"\\1c&HFFFFFF&\\1a&H{rng.randint(20, 110):02X}&\\blur2"
    return path, _circle(rng.uniform(2.5, 7)), tags, "\\fad(1200,1200)"


def _bokeh(rng):
    path = _wander(rng, rng.uniform(7, 12), 220)
    colour = rng.choice(("&HFFC8A0&", "&HC8A0FF&", "&H96DCFF&", "&HFFFFFF&"))
    tags = f"\\1c{colour}\\1a&H{rng.randint(175, 215):02X}&\\blur7"
    return path, _circle(rng.uniform(26, 80)), tags, "\\fad(2500,2500)"


def _fireflies(rng):
    path = _wander(rng, rng.uniform(2.5, 5), 150)
    r = rng.uniform(3, 5.5)
    tags = f"\\1c&H8CFFF0&\\3c&H20C8D0&\\bord{r:.0f}\\3a&H90&\\blur5"
    return path, _circle(r), tags, "\\fad(700,900)"


def _stars(rng):
    x, y = rng.uniform(0, WIDTH), rng.uniform(0, HEIGHT)
    seconds = rng.uniform(1.2, 3.2)
    colour = rng.choice(("&HFFFFFF&", "&HFFF0DC&", "&HC8F0FF&"))
    tags = f"\\1c{colour}\\blur1"
    return (x, y, x, y, seconds), _star(rng.uniform(4, 13)), tags, "\\fad(600,600)"


def _confetti(rng):
    path = _fall(rng, rng.uniform(4.5, 8), 260)
    colour = rng.choice(("&H643CFF&", "&HED3A7C&", "&H0B9EF5&", "&H81B910&",
                         "&HE9A50E&", "&H5CE0FF&"))
    spin = rng.choice((-1, 1)) * rng.randint(360, 1080)
    tags = f"\\1c{colour}\\frz{rng.randint(0, 359)}\\t(\\frz{spin})"
    return path, _rect(rng.uniform(10, 16), rng.uniform(5, 9)), tags, ""


def _bubbles(rng):
    r = rng.uniform(8, 30)
    path = _rise(rng, rng.uniform(8, 15), 140)
    tags = "\\1a&HE8&\\1c&HFFFFFF&\\bord2\\3c&HFFF0DC&\\3a&H60&\\blur1"
    return path, _circle(r), tags, "\\fad(600,600)"


def _embers(rng):
    path = _rise(rng, rng.uniform(4, 9), 240)
    colour = rng.choice(("&H1E78FF&", "&H00A5FF&", "&H50C8FF&"))
    tags = f"\\1c{colour}\\3c&H0050FF&\\bord2\\3a&HA0&\\blur3"
    return path, _circle(rng.uniform(1.5, 4)), tags, "\\fad(300,2000)"


def _hearts(rng):
    path = _rise(rng, rng.uniform(7, 13), 180)
    colour = rng.choice(("&H643CFF&", "&HA064FF&", "&HC8A0FF&"))
    tags = f"\\1c{colour}\\1a&H{rng.randint(30, 100):02X}&\\frz{rng.randint(-25, 25)}"
    return path, _heart(rng.uniform(9, 22)), tags, "\\fad(500,900)"


def _petals(rng):
    path = _fall(rng, rng.uniform(9, 15), 320)
    colour = rng.choice(("&HDCC8FF&", "&HC8AAFF&", "&HF0E6FF&"))
    start = rng.randint(0, 359)
    spin = start + rng.choice((-1, 1)) * rng.randint(120, 420)
    tags = f"\\1c{colour}\\1a&H30&\\frz{start}\\t(\\frz{spin})"
    return path, _petal(rng.uniform(9, 17)), tags, ""


# id -> (label, particles on screen at amount 50, builder)
EFFECTS = {
    "snow":      ("Snow", 120, _snow),
    "rain":      ("Rain", 70, _rain),
    "particles": ("Floating particles", 80, _particles),
    "bokeh":     ("Bokeh lights", 16, _bokeh),
    "fireflies": ("Fireflies", 26, _fireflies),
    "stars":     ("Twinkling stars", 60, _stars),
    "confetti":  ("Confetti", 70, _confetti),
    "bubbles":   ("Bubbles", 28, _bubbles),
    "embers":    ("Rising embers", 70, _embers),
    "hearts":    ("Hearts", 26, _hearts),
    "petals":    ("Blossom petals", 40, _petals),
}

CHOICES = (("none", "None"), *((key, value[0]) for key, value in EFFECTS.items()))


def _time(seconds: float) -> str:
    total = max(0, int(round(seconds * 100)))
    hours, rest = divmod(total, 360_000)
    minutes, rest = divmod(rest, 6_000)
    secs, cs = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def effect_events(name: str, duration: float, amount: float = 50, speed: float = 100) -> list[str]:
    """Dialogue lines for one effect over `duration` seconds.

    The same inputs always give the same picture, so a re-render matches the
    first render. Unknown names and empty durations give nothing.
    """
    if name not in EFFECTS or not math.isfinite(duration) or duration <= 0:
        return []
    _label, base, builder = EFFECTS[name]
    count = max(1, round(base * max(5.0, min(100.0, float(amount))) / 50))
    pace = max(0.25, min(3.0, float(speed) / 100))
    rng = random.Random(f"{name}:{count}")

    events: list[str] = []
    per_slot = MAX_EVENTS // count
    for _ in range(count):
        # Start part-way through a life so the screen is already full at 0:00.
        clock = None
        for _life in range(per_slot):
            (x0, y0, x1, y1, seconds), shape, tags, fade = builder(rng)
            seconds /= pace
            if clock is None:
                clock = -rng.uniform(0, seconds)
            start, end = clock, clock + seconds
            clock = end
            if end < 0.02:          # nothing visible before the video starts
                continue
            if start > duration - 0.02:
                break
            # Clip to the video, keeping the particle on its path.
            first = max(0.0, -start) / seconds
            last = min(1.0, (duration - start) / seconds)
            xa, ya = x0 + (x1 - x0) * first, y0 + (y1 - y0) * first
            xb, yb = x0 + (x1 - x0) * last, y0 + (y1 - y0) * last
            events.append(
                f"Dialogue: 0,{_time(max(0.0, start))},{_time(min(duration, end))},"
                f"Default,,0,0,0,,{{\\an5\\bord0\\shad0"
                f"\\move({xa:.0f},{ya:.0f},{xb:.0f},{yb:.0f}){fade}{tags}\\p1}}{shape}{{\\p0}}"
            )
            if end >= duration:
                break
    return events
