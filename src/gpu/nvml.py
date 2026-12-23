"""NVIDIA NVML GPU backend (Windows & Linux)."""

from __future__ import annotations

import logging
from typing import Callable

from src.gpu.base import _Candidate, classify_gpu_is_discrete

logger = logging.getLogger(__name__)


class NvmlGpuMonitor:
    def __init__(self, pynvml_mod, handle, name: str, is_discrete: bool) -> None:
        self._pynvml = pynvml_mod
        self._handle = handle
        self.name = name
        self.backend = "nvml"
        self.vendor = "nvidia"
        self.is_discrete = is_discrete

    def read_metrics(self) -> dict[str, int | None]:
        """Read temperature, utilization, and VRAM independently so one unsupported
        metric does not zero out the others."""
        temp_c: int | None = None
        util_pct: int | None = None
        vram_used_mb: int | None = None

        try:
            temp = self._pynvml.nvmlDeviceGetTemperature(
                self._handle, self._pynvml.NVML_TEMPERATURE_GPU
            )
            temp_c = int(temp)
        except Exception as exc:
            logger.debug("NVML temp read failed for %s: %s", self.name, exc)

        try:
            util = self._pynvml.nvmlDeviceGetUtilizationRates(self._handle).gpu
            util_pct = int(util)
        except Exception as exc:
            logger.debug("NVML utilization read failed for %s: %s", self.name, exc)

        try:
            mem = self._pynvml.nvmlDeviceGetMemoryInfo(self._handle)
            vram_used_mb = int(mem.used // (1024 * 1024))
        except Exception as exc:
            logger.debug("NVML memory read failed for %s: %s", self.name, exc)

        return {
            "temp_c": temp_c,
            "util_pct": util_pct,
            "vram_used_mb": vram_used_mb,
        }

    def close(self) -> None:
        try:
            self._pynvml.nvmlShutdown()
        except Exception as exc:
            logger.debug("NVML shutdown failed: %s", exc)


def _discover_nvml() -> tuple[list[_Candidate], Callable[[], None] | None]:
    try:
        import pynvml

        pynvml.nvmlInit()
    except Exception as exc:
        logger.debug("NVML backend unavailable: %s", exc)
        return [], None

    candidates: list[_Candidate] = []
    try:
        count = pynvml.nvmlDeviceGetCount()
        for idx in range(count):
            handle = pynvml.nvmlDeviceGetHandleByIndex(idx)
            raw_name = pynvml.nvmlDeviceGetName(handle)
            name = (
                raw_name.decode("utf-8", errors="ignore")
                if isinstance(raw_name, bytes)
                else str(raw_name)
            )
            try:
                vram_total_mb = int(
                    pynvml.nvmlDeviceGetMemoryInfo(handle).total // (1024 * 1024)
                )
            except Exception:
                vram_total_mb = 0
            is_discrete = classify_gpu_is_discrete(name, vram_total_mb, explicit_flag=True)
            candidates.append(
                _Candidate(
                    vendor="nvidia",
                    backend="nvml",
                    name=name,
                    is_discrete=is_discrete,
                    vram_total_mb=vram_total_mb,
                    backend_rank=30,
                    open_monitor=lambda h=handle, n=name, d=is_discrete: NvmlGpuMonitor(
                        pynvml, h, n, d
                    ),
                )
            )
    except Exception as exc:
        logger.debug("NVML device enumeration failed: %s", exc)
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass
        return [], None

    if not candidates:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass
        return [], None

    def cleanup() -> None:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass

    return candidates, cleanup
