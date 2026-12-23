"""Common GPU monitor types, classification heuristics, and file helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

EMPTY_GPU_METRICS: dict[str, int | None] = {
    "temp_c": None,
    "util_pct": None,
    "vram_used_mb": None,
}

_INTEGRATED_NAME_RE = re.compile(
    r"\bradeon(?:\(tm\))?\s+graphics\b"
    r"|\bradeon\s+(?:vega\s*\d{0,2}|\d{3}m|80\d{2}s)\b"
    r"|\b(?:picasso|renoir|cezanne|barcelo|rembrandt|phoenix|hawk\s*point|strix|raphael|granite\s*ridge)\b"
    r"|\bintel\(r\)\s+(?:uhd|iris|hd|arc\(tm\)\s+graphics)\b",
    re.IGNORECASE,
)

_DISCRETE_NAME_RE = re.compile(
    r"\b(?:rx\s*\d|r9\s*\d|r7\s*\d|r5\s*\d|radeon\s+pro|instinct|firepro|radeon\s+vii|vega\s+(?:56|64|frontier))\b"
    r"|\b(?:geforce|rtx\s*\d|gtx\s*\d|quadro|tesla|titan)\b"
    r"|\barc\s+[ab]\d{3}\b",
    re.IGNORECASE,
)


class GpuMonitor(Protocol):
    """Interface for GPU telemetry readers."""

    name: str
    backend: str
    vendor: str
    is_discrete: bool

    def read_metrics(self) -> dict[str, int | None]:
        """Return {'temp_c', 'util_pct', 'vram_used_mb'}."""

    def close(self) -> None:
        """Release underlying driver/library resources."""


@dataclass
class _Candidate:
    vendor: str
    backend: str
    name: str
    is_discrete: bool
    vram_total_mb: int
    backend_rank: int
    open_monitor: Callable[[], GpuMonitor]


def classify_gpu_is_discrete(
    name: str,
    vram_total_mb: int | None = None,
    explicit_flag: bool | None = None,
) -> bool:
    """Determine whether a GPU is discrete (True) or integrated (False)."""
    if explicit_flag is not None:
        return explicit_flag

    if name:
        if _INTEGRATED_NAME_RE.search(name):
            return False
        if _DISCRETE_NAME_RE.search(name):
            return True

    if vram_total_mb is not None:
        return vram_total_mb >= 3072

    return False


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None
