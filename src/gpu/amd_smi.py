"""Linux AMD SMI backend (ROCm amdsmi)."""

from __future__ import annotations

import logging
import platform
from pathlib import Path
from typing import Callable

from src.gpu.amd_sysfs import _linux_sysfs_is_discrete, _load_kfd_apu_map
from src.gpu.base import _Candidate, classify_gpu_is_discrete

logger = logging.getLogger(__name__)


class AmdSmiGpuMonitor:
    def __init__(self, amdsmi_mod, handle, name: str, is_discrete: bool) -> None:
        self._amdsmi = amdsmi_mod
        self._handle = handle
        self.name = name
        self.backend = "amdsmi"
        self.vendor = "amd"
        self.is_discrete = is_discrete

    def read_metrics(self) -> dict[str, int | None]:
        temp_c: int | None = None
        util_pct: int | None = None
        vram_used_mb: int | None = None

        try:
            temp = self._amdsmi.amdsmi_get_temp_metric(
                self._handle,
                self._amdsmi.AmdSmiTemperatureType.EDGE,
                self._amdsmi.AmdSmiTemperatureMetric.CURRENT,
            )
            if temp is not None:
                temp_val = int(temp)
                temp_c = temp_val // 1000 if temp_val > 200 else temp_val
        except Exception as exc:
            logger.debug("amdsmi temp read failed for %s: %s", self.name, exc)

        try:
            activity = self._amdsmi.amdsmi_get_gpu_activity(self._handle)
            gfx = activity.get("gfx_activity")
            if gfx is not None:
                util_pct = int(gfx)
        except Exception as exc:
            logger.debug("amdsmi activity read failed for %s: %s", self.name, exc)

        try:
            vram = self._amdsmi.amdsmi_get_gpu_vram_usage(self._handle)
            used = vram.get("vram_used")
            if used is not None:
                vram_used_mb = int(used)
        except Exception as exc:
            logger.debug("amdsmi VRAM read failed for %s: %s", self.name, exc)

        return {
            "temp_c": temp_c,
            "util_pct": util_pct,
            "vram_used_mb": vram_used_mb,
        }

    def close(self) -> None:
        try:
            self._amdsmi.amdsmi_shut_down()
        except Exception as exc:
            logger.debug("amdsmi shutdown failed: %s", exc)


def _discover_amdsmi() -> tuple[list[_Candidate], Callable[[], None] | None]:
    if platform.system() != "Linux":
        return [], None

    try:
        import amdsmi

        amdsmi.amdsmi_init()
    except Exception as exc:
        logger.debug("amdsmi backend unavailable: %s", exc)
        return [], None

    kfd_apu_map = _load_kfd_apu_map()
    candidates: list[_Candidate] = []
    try:
        handles = amdsmi.amdsmi_get_processor_handles()
        for handle in handles:
            try:
                asic = amdsmi.amdsmi_get_gpu_asic_info(handle)
                name = asic.get("market_name") or "AMD GPU"
            except Exception:
                asic = {}
                name = "AMD GPU"

            vram_total_mb = 0
            try:
                vram = amdsmi.amdsmi_get_gpu_vram_usage(handle)
                vram_total_mb = int(vram.get("vram_total") or 0)
            except Exception:
                pass

            explicit_discrete: bool | None = None
            if "is_apu" in asic:
                explicit_discrete = not bool(asic["is_apu"])
            else:
                try:
                    bdf = amdsmi.amdsmi_get_gpu_device_bdf(handle)
                    pci_dir = Path("/sys/bus/pci/devices") / str(bdf)
                    if pci_dir.is_dir():
                        explicit_discrete = _linux_sysfs_is_discrete(
                            pci_dir, name, vram_total_mb, kfd_apu_map
                        )
                except Exception:
                    pass

            is_discrete = classify_gpu_is_discrete(name, vram_total_mb, explicit_discrete)

            probe = AmdSmiGpuMonitor(amdsmi, handle, name, is_discrete).read_metrics()
            if all(v is None for v in probe.values()):
                continue

            candidates.append(
                _Candidate(
                    vendor="amd",
                    backend="amdsmi",
                    name=name,
                    is_discrete=is_discrete,
                    vram_total_mb=vram_total_mb,
                    backend_rank=25,
                    open_monitor=lambda h=handle, n=name, d=is_discrete: AmdSmiGpuMonitor(
                        amdsmi, h, n, d
                    ),
                )
            )
    except Exception as exc:
        logger.debug("amdsmi device enumeration failed: %s", exc)
        try:
            amdsmi.amdsmi_shut_down()
        except Exception:
            pass
        return [], None

    if not candidates:
        try:
            amdsmi.amdsmi_shut_down()
        except Exception:
            pass
        return [], None

    def cleanup() -> None:
        try:
            amdsmi.amdsmi_shut_down()
        except Exception:
            pass

    return candidates, cleanup
