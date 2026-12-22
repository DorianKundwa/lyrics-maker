"""Size CPU and memory use to what the computer has free right now.

Every heavy step asks as it starts, so a quiet machine is used fully and a busy
one is left room. Nothing here is a setting.
"""

from __future__ import annotations

import psutil

# What one more song needs: Demucs, a Whisper model and FFmpeg together.
_GB_PER_SONG = 3.0
# Below this, WhisperX transcribes one chunk at a time.
_LOW_MEMORY_GB = 4.0

_LOGICAL = psutil.cpu_count() or 4
_PHYSICAL = psutil.cpu_count(logical=False) or _LOGICAL


def free_gb() -> float:
    return psutil.virtual_memory().available / 1024 ** 3


def _idle_threads(ceiling: int) -> int:
    """Idle logical CPUs, never under a quarter of the machine or over `ceiling`."""
    idle = round(_LOGICAL * (1 - psutil.cpu_percent(interval=0.5) / 100))
    return max(1, min(ceiling, max(idle, _LOGICAL // 4)))


def model_threads() -> int:
    """Threads for Demucs and Whisper, which gain nothing past the physical cores."""
    return _idle_threads(_PHYSICAL)


def render_threads() -> int:
    """Threads for one FFmpeg encode, leaving a CPU for the rest of the PC."""
    return _idle_threads(max(1, _LOGICAL - 1))


def batch_size() -> int:
    return 4 if free_gb() >= _LOW_MEMORY_GB else 1


def room_for_another_song() -> bool:
    return free_gb() >= _GB_PER_SONG
