"""Linux AMD GPU backend via amdgpu sysfs and KFD topology."""

from __future__ import annotations

import os
import platform
import re
from pathlib import Path

from src.gpu.base import _Candidate, _read_int, _read_text, classify_gpu_is_discrete


def _parse_pci_location_id(bdf: str) -> int | None:
    """Convert PCI BDF like '0000:03:00.0' into KFD location_id ((bus<<8)|(dev<<3)|fn)."""
    match = re.match(r"^[0-9a-fA-F]+:([0-9a-fA-F]{2}):([0-9a-fA-F]{2})\.([0-7])$", bdf.strip())
    if not match:
        return None
    bus = int(match.group(1), 16)
    dev = int(match.group(2), 16)
    fn = int(match.group(3), 16)
    return (bus << 8) | (dev << 3) | fn


def _load_kfd_apu_map() -> dict[int, bool]:
    """Map PCI location_id -> is_apu from /sys/class/kfd/kfd/topology/nodes/*/properties."""
    result: dict[int, bool] = {}
    kfd_root = Path("/sys/class/kfd/kfd/topology/nodes")
    if not kfd_root.is_dir():
        return result

    for prop_file in kfd_root.glob("*/properties"):
        text = _read_text(prop_file)
        if not text:
            continue
        props: dict[str, int] = {}
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2:
                try:
                    props[parts[0]] = int(parts[1])
                except ValueError:
                    continue
        if "location_id" in props and "is_apu" in props:
            result[props["location_id"]] = bool(props["is_apu"])
    return result


def _linux_sysfs_is_discrete(
    device_dir: Path,
    name: str,
    vram_total_mb: int | None,
    kfd_apu_map: dict[int, bool],
) -> bool:
    gpu_type = _read_text(device_dir / "gpu_type")
    if gpu_type:
        lowered = gpu_type.lower()
        if "discrete" in lowered:
            return True
        if "integrated" in lowered:
            return False

    apu_flag = _read_int(device_dir / "apu")
    if apu_flag is not None:
        return apu_flag == 0

    bdf = os.path.basename(os.path.realpath(device_dir))
    loc_id = _parse_pci_location_id(bdf)
    if loc_id is not None and loc_id in kfd_apu_map:
        return not kfd_apu_map[loc_id]

    return classify_gpu_is_discrete(name, vram_total_mb)


def _find_amd_sysfs_temp_file(device_dir: Path) -> Path | None:
    hwmon_root = device_dir / "hwmon"
    if not hwmon_root.is_dir():
        return None
    for hwmon_dir in sorted(hwmon_root.glob("hwmon*")):
        for label_file in sorted(hwmon_dir.glob("temp*_label")):
            label = (_read_text(label_file) or "").lower()
            if label == "edge":
                candidate = hwmon_dir / label_file.name.replace("_label", "_input")
                if candidate.is_file():
                    return candidate
        fallback = hwmon_dir / "temp1_input"
        if fallback.is_file():
            return fallback
    return None


class AmdSysfsGpuMonitor:
    def __init__(self, device_dir: Path, name: str, is_discrete: bool) -> None:
        self._device_dir = device_dir
        self._temp_file = _find_amd_sysfs_temp_file(device_dir)
        self._busy_file = device_dir / "gpu_busy_percent"
        self._vram_used_file = device_dir / "mem_info_vram_used"
        self.name = name
        self.backend = "sysfs"
        self.vendor = "amd"
        self.is_discrete = is_discrete

    def read_metrics(self) -> dict[str, int | None]:
        temp_c = None
        if self._temp_file is not None:
            raw_temp = _read_int(self._temp_file)
            if raw_temp is not None:
                temp_c = raw_temp // 1000 if raw_temp > 200 else raw_temp

        util_pct = _read_int(self._busy_file)

        vram_used_mb = None
        raw_vram = _read_int(self._vram_used_file)
        if raw_vram is not None:
            vram_used_mb = raw_vram // (1024 * 1024)

        return {
            "temp_c": temp_c,
            "util_pct": util_pct,
            "vram_used_mb": vram_used_mb,
        }

    def close(self) -> None:
        pass


def _discover_amd_sysfs() -> list[_Candidate]:
    if platform.system() != "Linux":
        return []

    drm_root = Path("/sys/class/drm")
    if not drm_root.is_dir():
        return []

    kfd_apu_map = _load_kfd_apu_map()
    candidates: list[_Candidate] = []

    for card_dir in sorted(drm_root.iterdir()):
        if not re.match(r"^card\d+$", card_dir.name):
            continue
        device_dir = card_dir / "device"
        vendor = (_read_text(device_dir / "vendor") or "").lower()
        if vendor != "0x1002":
            continue

        driver_path = device_dir / "driver"
        if driver_path.exists() and os.path.basename(os.path.realpath(driver_path)) != "amdgpu":
            continue

        bdf = os.path.basename(os.path.realpath(device_dir))
        product_name = _read_text(device_dir / "product_name")
        name = product_name or f"AMD GPU ({bdf})"

        vram_bytes = _read_int(device_dir / "mem_info_vram_total")
        vram_total_mb = (vram_bytes // (1024 * 1024)) if vram_bytes is not None else 0

        has_sensor = (
            (device_dir / "gpu_busy_percent").is_file()
            or (device_dir / "mem_info_vram_used").is_file()
            or _find_amd_sysfs_temp_file(device_dir) is not None
        )
        if not has_sensor:
            continue

        is_discrete = _linux_sysfs_is_discrete(device_dir, name, vram_total_mb, kfd_apu_map)
        candidates.append(
            _Candidate(
                vendor="amd",
                backend="sysfs",
                name=name,
                is_discrete=is_discrete,
                vram_total_mb=vram_total_mb,
                backend_rank=20,
                open_monitor=lambda d=device_dir, n=name, disc=is_discrete: AmdSysfsGpuMonitor(
                    d, n, disc
                ),
            )
        )

    return candidates
