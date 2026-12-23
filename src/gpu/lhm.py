"""Windows LibreHardwareMonitorLib backend (AMD, NVIDIA, and Intel GPUs via pythonnet)."""

from __future__ import annotations

import logging
import os
import platform
import sys
from pathlib import Path
from typing import Callable, Iterator

from src.gpu.base import EMPTY_GPU_METRICS, _Candidate, classify_gpu_is_discrete

logger = logging.getLogger(__name__)


def _find_lhm_dll() -> Path | None:
    env_path = os.getenv("LHM_DLL_PATH")
    search_paths: list[Path] = []
    if env_path:
        search_paths.append(Path(env_path))

    gpu_pkg_dir = Path(__file__).resolve().parent
    src_dir = gpu_pkg_dir.parent
    repo_root = src_dir.parent
    search_paths.extend(
        [
            Path.cwd() / "LibreHardwareMonitorLib.dll",
            Path.cwd() / "lib" / "LibreHardwareMonitorLib.dll",
            repo_root / "LibreHardwareMonitorLib.dll",
            repo_root / "lib" / "LibreHardwareMonitorLib.dll",
            src_dir / "LibreHardwareMonitorLib.dll",
        ]
    )

    for path in search_paths:
        if path.is_file():
            return path
    return None


def _lhm_sensor_to_mb(sensor) -> int | None:
    val = sensor.Value
    if val is None:
        return None
    sensor_type = str(sensor.SensorType)
    if sensor_type == "SmallData":
        return int(round(float(val)))
    if sensor_type == "Data":
        return int(round(float(val) * 1024))
    return None


def _update_lhm_tree(hardware) -> None:
    """Recursively update hardware and any nested SubHardware nodes."""
    hardware.Update()
    for sub in getattr(hardware, "SubHardware", ()) or ():
        _update_lhm_tree(sub)


def _iter_lhm_sensors(hardware) -> Iterator:
    """Yield sensors from `hardware` and any nested `SubHardware`."""
    for sensor in getattr(hardware, "Sensors", ()) or ():
        yield sensor
    for sub in getattr(hardware, "SubHardware", ()) or ():
        yield from _iter_lhm_sensors(sub)


def _extract_lhm_metrics(hardware) -> dict[str, int | None]:
    temp_core: int | None = None
    temp_hotspot: int | None = None
    temp_any: int | None = None

    util_core: int | None = None
    util_3d: int | None = None
    util_any: int | None = None

    vram_used: int | None = None
    vram_d3d: int | None = None

    for sensor in _iter_lhm_sensors(hardware):
        val = sensor.Value
        if val is None:
            continue
        s_type = str(sensor.SensorType)
        s_name = str(sensor.Name)

        if s_type == "Temperature":
            iv = int(round(float(val)))
            if s_name == "GPU Core":
                temp_core = iv
            elif "Hot Spot" in s_name:
                temp_hotspot = iv
            elif temp_any is None:
                temp_any = iv

        elif s_type == "Load":
            iv = int(round(float(val)))
            if s_name == "GPU Core":
                util_core = iv
            elif s_name == "D3D 3D":
                util_3d = iv
            elif util_any is None and "Memory" not in s_name:
                util_any = iv

        elif s_type in ("SmallData", "Data"):
            if s_name == "GPU Memory Used":
                vram_used = _lhm_sensor_to_mb(sensor)
            elif s_name == "D3D Dedicated Memory Used":
                vram_d3d = _lhm_sensor_to_mb(sensor)

    return {
        "temp_c": (
            temp_core
            if temp_core is not None
            else (temp_hotspot if temp_hotspot is not None else temp_any)
        ),
        "util_pct": (
            util_core
            if util_core is not None
            else (util_3d if util_3d is not None else util_any)
        ),
        "vram_used_mb": vram_used if vram_used is not None else vram_d3d,
    }


class LhmGpuMonitor:
    def __init__(self, computer, hardware, vendor: str, name: str, is_discrete: bool) -> None:
        self._computer = computer
        self._hardware = hardware
        self.name = name
        self.backend = "lhm"
        self.vendor = vendor
        self.is_discrete = is_discrete

    def read_metrics(self) -> dict[str, int | None]:
        try:
            _update_lhm_tree(self._hardware)
            return _extract_lhm_metrics(self._hardware)
        except Exception as exc:
            logger.debug("LHM metric update failed for %s: %s", self.name, exc)
            return dict(EMPTY_GPU_METRICS)

    def close(self) -> None:
        try:
            self._computer.Close()
        except Exception as exc:
            logger.debug("LHM computer close failed: %s", exc)


def _discover_lhm() -> tuple[list[_Candidate], Callable[[], None] | None]:
    if platform.system() != "Windows":
        return [], None

    dll_path = _find_lhm_dll()
    if dll_path is None:
        return [], None

    try:
        import clr

        dll_dir = str(dll_path.parent)
        if dll_dir not in sys.path:
            sys.path.insert(0, dll_dir)
        clr.AddReference(dll_path.stem)
        from LibreHardwareMonitor.Hardware import Computer
    except Exception as exc:
        logger.debug("LibreHardwareMonitor backend unavailable: %s", exc)
        return [], None

    computer = Computer()
    computer.IsGpuEnabled = True
    try:
        computer.Open()
    except Exception as exc:
        logger.debug("LibreHardwareMonitor Computer.Open() failed: %s", exc)
        return [], None

    candidates: list[_Candidate] = []
    try:
        for hw in computer.Hardware:
            hw_type = str(hw.HardwareType)
            if hw_type == "GpuNvidia":
                vendor = "nvidia"
            elif hw_type == "GpuAmd":
                vendor = "amd"
            elif hw_type == "GpuIntel":
                vendor = "intel"
            else:
                continue

            _update_lhm_tree(hw)
            probe = _extract_lhm_metrics(hw)
            if all(v is None for v in probe.values()):
                logger.debug("Skipping LHM device %s: no readable telemetry sensors", hw.Name)
                continue

            vram_total_mb = 0
            for sensor in _iter_lhm_sensors(hw):
                if str(sensor.Name) in ("GPU Memory Total", "D3D Dedicated Memory Total"):
                    mb = _lhm_sensor_to_mb(sensor)
                    if mb is not None and mb > vram_total_mb:
                        vram_total_mb = mb

            name = str(hw.Name)
            is_discrete = classify_gpu_is_discrete(name, vram_total_mb)
            candidates.append(
                _Candidate(
                    vendor=vendor,
                    backend="lhm",
                    name=name,
                    is_discrete=is_discrete,
                    vram_total_mb=vram_total_mb,
                    backend_rank=10,
                    open_monitor=lambda c=computer, h=hw, v=vendor, n=name, d=is_discrete: LhmGpuMonitor(
                        c, h, v, n, d
                    ),
                )
            )
    except Exception as exc:
        logger.debug("LHM device enumeration failed: %s", exc)
        try:
            computer.Close()
        except Exception:
            pass
        return [], None

    if not candidates:
        try:
            computer.Close()
        except Exception:
            pass
        return [], None

    def cleanup() -> None:
        try:
            computer.Close()
        except Exception:
            pass

    return candidates, cleanup
