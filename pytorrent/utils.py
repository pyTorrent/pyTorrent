from __future__ import annotations

import psutil

_process: psutil.Process | None = None


def process_cpu_percent() -> float:
    """CPU use of pyTorrent since the last call. A new Process object would always answer 0."""
    global _process
    if _process is None:
        _process = psutil.Process()
        _process.cpu_percent()
    return _process.cpu_percent()


def human_size(num: int | float | None, suffix: str = "B") -> str:
    value = float(num or 0)
    for unit in ["", "K", "M", "G", "T", "P"]:
        if abs(value) < 1024.0:
            return f"{value:3.1f} {unit}{suffix}" if unit else f"{int(value)} {suffix}"
        value /= 1024.0
    return f"{value:.1f} E{suffix}"


def human_rate(num: int | float | None) -> str:
    return f"{human_size(num)}/s"
