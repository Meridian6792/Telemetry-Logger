"""GPU backend discovery and priority selection."""

from __future__ import annotations

import logging
import os
from typing import Callable

from src.gpu.amd_adl import _discover_amd_adl
from src.gpu.amd_smi import _discover_amdsmi
from src.gpu.amd_sysfs import _discover_amd_sysfs
from src.gpu.base import GpuMonitor, _Candidate
from src.gpu.lhm import _discover_lhm
from src.gpu.nvml import _discover_nvml

logger = logging.getLogger(__name__)

VALID_GPU_BACKENDS = ("auto", "nvidia", "amd", "intel", "none", "off", "disabled")


def _vendor_priority(vendor: str) -> int:
    if vendor in ("nvidia", "amd"):
        return 2
    return 1  # intel or others


def create_gpu_monitor(preferred_backend: str | None = None) -> GpuMonitor | None:
    """Discover available GPUs across backends and select the best match.

    preferred_backend: 'auto' (default), 'nvidia', 'amd', 'intel', or 'none'.
    """
    mode = (preferred_backend or os.getenv("GPU_BACKEND", "auto")).strip().lower()
    if mode not in VALID_GPU_BACKENDS:
        logger.warning(
            "Unknown GPU_BACKEND=%r (expected one of: %s); GPU monitoring disabled.",
            mode,
            ", ".join(VALID_GPU_BACKENDS),
        )
        return None

    if mode in ("none", "off", "disabled"):
        return None

    candidates: list[_Candidate] = []
    cleanups: dict[str, Callable[[], None]] = {}

    if mode in ("auto", "nvidia"):
        nvml_cands, nvml_cleanup = _discover_nvml()
        candidates.extend(nvml_cands)
        if nvml_cleanup:
            cleanups["nvml"] = nvml_cleanup

    if mode in ("auto", "amd"):
        amdsmi_cands, amdsmi_cleanup = _discover_amdsmi()
        candidates.extend(amdsmi_cands)
        if amdsmi_cleanup:
            cleanups["amdsmi"] = amdsmi_cleanup

        adl_cands, adl_cleanup = _discover_amd_adl()
        candidates.extend(adl_cands)
        if adl_cleanup:
            cleanups["adl"] = adl_cleanup

        candidates.extend(_discover_amd_sysfs())

    if mode in ("auto", "nvidia", "amd", "intel"):
        lhm_cands, lhm_cleanup = _discover_lhm()
        if mode in ("nvidia", "amd", "intel"):
            lhm_cands = [c for c in lhm_cands if c.vendor == mode]
        candidates.extend(lhm_cands)
        if lhm_cleanup:
            cleanups["lhm"] = lhm_cleanup

    if not candidates:
        for fn in cleanups.values():
            fn()
        return None

    # Sort descending: dGPU before iGPU, then NVIDIA/AMD over Intel,
    # then native backend over LHM, then larger VRAM.
    candidates.sort(
        key=lambda c: (
            c.is_discrete,
            _vendor_priority(c.vendor),
            c.backend_rank,
            c.vram_total_mb,
        ),
        reverse=True,
    )

    winner = candidates[0]
    for backend_name, cleanup_fn in cleanups.items():
        if backend_name != winner.backend:
            cleanup_fn()

    return winner.open_monitor()
