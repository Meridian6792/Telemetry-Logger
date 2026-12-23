"""Compatibility shim re-exporting the modular `src.gpu` package."""

from src.gpu import (
    EMPTY_GPU_METRICS,
    VALID_GPU_BACKENDS,
    AmdAdlGpuMonitor,
    AmdSmiGpuMonitor,
    AmdSysfsGpuMonitor,
    GpuMonitor,
    LhmGpuMonitor,
    NvmlGpuMonitor,
    classify_gpu_is_discrete,
    create_gpu_monitor,
)

__all__ = [
    "EMPTY_GPU_METRICS",
    "VALID_GPU_BACKENDS",
    "GpuMonitor",
    "classify_gpu_is_discrete",
    "create_gpu_monitor",
    "NvmlGpuMonitor",
    "AmdSysfsGpuMonitor",
    "AmdSmiGpuMonitor",
    "AmdAdlGpuMonitor",
    "LhmGpuMonitor",
]
