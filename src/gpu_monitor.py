"""Cross-platform GPU telemetry monitor supporting NVIDIA and AMD (dGPU & iGPU).

Priority order in 'auto' mode:
1. Discrete GPU (dGPU) over integrated GPU (iGPU).
2. Native vendor/OS backends (NVML, AMD SMI, ADL2, Linux sysfs) over LibreHardwareMonitor.
3. Larger total VRAM when multiple GPUs of the same tier are present.
"""

from __future__ import annotations

import logging
import os
import platform
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

logger = logging.getLogger(__name__)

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


# ---------------------------------------------------------------------------
# NVIDIA NVML Backend (Windows & Linux)
# ---------------------------------------------------------------------------

class NvmlGpuMonitor:
    def __init__(self, pynvml_mod, handle, name: str, is_discrete: bool) -> None:
        self._pynvml = pynvml_mod
        self._handle = handle
        self.name = name
        self.backend = "nvml"
        self.vendor = "nvidia"
        self.is_discrete = is_discrete

    def read_metrics(self) -> dict[str, int | None]:
        try:
            temp = self._pynvml.nvmlDeviceGetTemperature(
                self._handle, self._pynvml.NVML_TEMPERATURE_GPU
            )
            util = self._pynvml.nvmlDeviceGetUtilizationRates(self._handle).gpu
            mem = self._pynvml.nvmlDeviceGetMemoryInfo(self._handle)
            return {
                "temp_c": int(temp),
                "util_pct": int(util),
                "vram_used_mb": int(mem.used // (1024 * 1024)),
            }
        except Exception as exc:
            logger.debug("NVML metric read failed for %s: %s", self.name, exc)
            return dict(EMPTY_GPU_METRICS)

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
            name = raw_name.decode("utf-8", errors="ignore") if isinstance(raw_name, bytes) else str(raw_name)
            try:
                vram_total_mb = int(pynvml.nvmlDeviceGetMemoryInfo(handle).total // (1024 * 1024))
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


# ---------------------------------------------------------------------------
# Linux AMD Helpers (KFD + sysfs)
# ---------------------------------------------------------------------------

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

        # Ensure at least one telemetry file exists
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


# ---------------------------------------------------------------------------
# Linux AMD SMI Backend (ROCm amdsmi)
# ---------------------------------------------------------------------------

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
        except Exception:
            pass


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

            # Verify amdsmi can actually read at least one metric for this device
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
    except Exception:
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


# ---------------------------------------------------------------------------
# Windows AMD ADL2 Backend (native atiadlxx.dll bundled with AMD drivers)
# ---------------------------------------------------------------------------

_ADL_OK = 0
_ADL_MAX_PATH = 256
_ADL_PMLOG_MAX_SENSORS = 256
_ADL_PMLOG_TEMPERATURE_EDGE = 8
_ADL_PMLOG_TEMPERATURE_HOTSPOT = 10
_ADL_PMLOG_TEMPERATURE_HOTSPOT_ALT = 27
_ADL_PMLOG_INFO_ACTIVITY_GFX = 19
_AMD_VENDOR_IDS = (1002, 0x1002)

_ADL_MALLOC_CALLBACK_REF = None


def _get_adl_malloc_callback():
    """Return a cached WINFUNCTYPE malloc callback safe from garbage collection."""
    global _ADL_MALLOC_CALLBACK_REF
    if _ADL_MALLOC_CALLBACK_REF is not None:
        return _ADL_MALLOC_CALLBACK_REF

    import ctypes

    kernel32 = ctypes.windll.kernel32
    kernel32.GetProcessHeap.argtypes = []
    kernel32.GetProcessHeap.restype = ctypes.c_void_p
    kernel32.HeapAlloc.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t]
    kernel32.HeapAlloc.restype = ctypes.c_void_p

    heap_handle = kernel32.GetProcessHeap()
    cb_type = ctypes.WINFUNCTYPE(ctypes.c_void_p, ctypes.c_int)

    @cb_type
    def _malloc(size: int):
        return kernel32.HeapAlloc(heap_handle, 0, max(1, int(size)))

    _ADL_MALLOC_CALLBACK_REF = _malloc
    return _ADL_MALLOC_CALLBACK_REF


def _make_adl_structures():
    import ctypes

    class AdapterInfo(ctypes.Structure):
        _fields_ = [
            ("iSize", ctypes.c_int),
            ("iAdapterIndex", ctypes.c_int),
            ("strUDID", ctypes.c_char * _ADL_MAX_PATH),
            ("iBusNumber", ctypes.c_int),
            ("iDeviceNumber", ctypes.c_int),
            ("iFunctionNumber", ctypes.c_int),
            ("iVendorID", ctypes.c_int),
            ("strAdapterName", ctypes.c_char * _ADL_MAX_PATH),
            ("strDisplayName", ctypes.c_char * _ADL_MAX_PATH),
            ("iPresent", ctypes.c_int),
            ("iExist", ctypes.c_int),
            ("strDriverPath", ctypes.c_char * _ADL_MAX_PATH),
            ("strDriverPathExt", ctypes.c_char * _ADL_MAX_PATH),
            ("strPNPString", ctypes.c_char * _ADL_MAX_PATH),
            ("iOSDisplayIndex", ctypes.c_int),
        ]

    class ADLSingleSensorData(ctypes.Structure):
        _fields_ = [
            ("supported", ctypes.c_int),
            ("value", ctypes.c_int),
        ]

    class ADLPMLogDataOutput(ctypes.Structure):
        _fields_ = [
            ("size", ctypes.c_int),
            ("sensors", ADLSingleSensorData * _ADL_PMLOG_MAX_SENSORS),
        ]

    class ADLMemoryInfo(ctypes.Structure):
        _fields_ = [
            ("iMemorySize", ctypes.c_longlong),
            ("strMemoryType", ctypes.c_char * _ADL_MAX_PATH),
            ("iMemoryBandwidth", ctypes.c_longlong),
        ]

    return AdapterInfo, ADLPMLogDataOutput, ADLMemoryInfo


class AmdAdlGpuMonitor:
    """Read AMD GPU metrics on Windows using the driver-bundled atiadlxx.dll."""

    def __init__(
        self,
        adl_dll,
        context,
        adapter_index: int,
        name: str,
        is_discrete: bool,
        pmlog_cls,
    ) -> None:
        self._adl = adl_dll
        self._context = context
        self._adapter_index = adapter_index
        self._pmlog_cls = pmlog_cls
        self.name = name
        self.backend = "adl"
        self.vendor = "amd"
        self.is_discrete = is_discrete

    def read_metrics(self) -> dict[str, int | None]:
        import ctypes

        temp_c: int | None = None
        util_pct: int | None = None
        vram_used_mb: int | None = None

        if hasattr(self._adl, "ADL2_New_QueryPMLogData_Get"):
            try:
                pm_out = self._pmlog_cls()
                pm_out.size = ctypes.sizeof(self._pmlog_cls)
                if (
                    self._adl.ADL2_New_QueryPMLogData_Get(
                        self._context, self._adapter_index, ctypes.byref(pm_out)
                    )
                    == _ADL_OK
                ):
                    edge = pm_out.sensors[_ADL_PMLOG_TEMPERATURE_EDGE]
                    hotspot = pm_out.sensors[_ADL_PMLOG_TEMPERATURE_HOTSPOT]
                    hotspot_alt = pm_out.sensors[_ADL_PMLOG_TEMPERATURE_HOTSPOT_ALT]
                    if edge.supported:
                        temp_c = int(edge.value)
                    elif hotspot.supported:
                        temp_c = int(hotspot.value)
                    elif hotspot_alt.supported:
                        temp_c = int(hotspot_alt.value)

                    gfx = pm_out.sensors[_ADL_PMLOG_INFO_ACTIVITY_GFX]
                    if gfx.supported:
                        util_pct = int(gfx.value)
            except Exception as exc:
                logger.debug("ADL2 PMLog read failed for %s: %s", self.name, exc)

        for fn_name in ("ADL2_Adapter_VRAMUsage_Get", "ADL2_Adapter_DedicatedVRAMUsage_Get"):
            if hasattr(self._adl, fn_name):
                try:
                    vram_mb = ctypes.c_int(0)
                    if (
                        getattr(self._adl, fn_name)(
                            self._context, self._adapter_index, ctypes.byref(vram_mb)
                        )
                        == _ADL_OK
                    ):
                        vram_used_mb = int(vram_mb.value)
                        break
                except Exception as exc:
                    logger.debug("ADL2 %s failed for %s: %s", fn_name, self.name, exc)

        return {
            "temp_c": temp_c,
            "util_pct": util_pct,
            "vram_used_mb": vram_used_mb,
        }

    def close(self) -> None:
        if self._context is not None:
            try:
                self._adl.ADL2_Main_Control_Destroy(self._context)
            except Exception:
                pass
            self._context = None


def _discover_amd_adl() -> tuple[list[_Candidate], Callable[[], None] | None]:
    if platform.system() != "Windows":
        return [], None

    import ctypes

    try:
        adl = ctypes.WinDLL("atiadlxx.dll")
    except OSError as exc:
        logger.debug("ADL2 backend unavailable (atiadlxx.dll not found): %s", exc)
        return [], None

    AdapterInfo, ADLPMLogDataOutput, ADLMemoryInfo = _make_adl_structures()

    malloc_cb = _get_adl_malloc_callback()
    try:
        adl.ADL2_Main_Control_Create.argtypes = [
            type(malloc_cb),
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        adl.ADL2_Main_Control_Create.restype = ctypes.c_int

        adl.ADL2_Main_Control_Destroy.argtypes = [ctypes.c_void_p]
        adl.ADL2_Main_Control_Destroy.restype = ctypes.c_int

        adl.ADL2_Adapter_NumberOfAdapters_Get.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        adl.ADL2_Adapter_NumberOfAdapters_Get.restype = ctypes.c_int

        adl.ADL2_Adapter_AdapterInfo_Get.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(AdapterInfo),
            ctypes.c_int,
        ]
        adl.ADL2_Adapter_AdapterInfo_Get.restype = ctypes.c_int

        if hasattr(adl, "ADL2_New_QueryPMLogData_Get"):
            adl.ADL2_New_QueryPMLogData_Get.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.POINTER(ADLPMLogDataOutput),
            ]
            adl.ADL2_New_QueryPMLogData_Get.restype = ctypes.c_int

        for fn_name in ("ADL2_Adapter_VRAMUsage_Get", "ADL2_Adapter_DedicatedVRAMUsage_Get"):
            if hasattr(adl, fn_name):
                fn = getattr(adl, fn_name)
                fn.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_int),
                ]
                fn.restype = ctypes.c_int

        if hasattr(adl, "ADL2_Adapter_MemoryInfo_Get"):
            adl.ADL2_Adapter_MemoryInfo_Get.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.POINTER(ADLMemoryInfo),
            ]
            adl.ADL2_Adapter_MemoryInfo_Get.restype = ctypes.c_int
    except AttributeError:
        return [], None

    context = ctypes.c_void_p()
    if adl.ADL2_Main_Control_Create(malloc_cb, 1, ctypes.byref(context)) != _ADL_OK:
        return [], None

    candidates: list[_Candidate] = []
    try:
        num_adapters = ctypes.c_int(0)
        if (
            adl.ADL2_Adapter_NumberOfAdapters_Get(context, ctypes.byref(num_adapters))
            != _ADL_OK
            or num_adapters.value <= 0
        ):
            adl.ADL2_Main_Control_Destroy(context)
            return [], None

        info_array = (AdapterInfo * num_adapters.value)()
        buf_size = ctypes.sizeof(AdapterInfo) * num_adapters.value
        if adl.ADL2_Adapter_AdapterInfo_Get(context, info_array, buf_size) != _ADL_OK:
            adl.ADL2_Main_Control_Destroy(context)
            return [], None

        seen_bdf: set[tuple[int, int, int]] = set()
        for info in info_array:
            if info.iVendorID not in _AMD_VENDOR_IDS or info.iExist == 0:
                continue
            bdf_key = (info.iBusNumber, info.iDeviceNumber, info.iFunctionNumber)
            if bdf_key in seen_bdf:
                continue

            name = info.strAdapterName.decode("utf-8", errors="ignore").strip("\x00").strip()
            if not name:
                name = f"AMD GPU (bus {info.iBusNumber}:{info.iDeviceNumber}.{info.iFunctionNumber})"

            vram_total_mb = 0
            if hasattr(adl, "ADL2_Adapter_MemoryInfo_Get"):
                mem_info = ADLMemoryInfo()
                if adl.ADL2_Adapter_MemoryInfo_Get(context, info.iAdapterIndex, ctypes.byref(mem_info)) == _ADL_OK:
                    vram_total_mb = max(0, int(mem_info.iMemorySize // (1024 * 1024)))

            is_discrete = classify_gpu_is_discrete(name, vram_total_mb)
            probe = AmdAdlGpuMonitor(
                adl, context, info.iAdapterIndex, name, is_discrete, ADLPMLogDataOutput
            ).read_metrics()
            if all(v is None for v in probe.values()):
                continue

            seen_bdf.add(bdf_key)
            candidates.append(
                _Candidate(
                    vendor="amd",
                    backend="adl",
                    name=name,
                    is_discrete=is_discrete,
                    vram_total_mb=vram_total_mb,
                    backend_rank=25,
                    open_monitor=lambda idx=info.iAdapterIndex, n=name, d=is_discrete: AmdAdlGpuMonitor(
                        adl, context, idx, n, d, ADLPMLogDataOutput
                    ),
                )
            )
    except Exception:
        try:
            adl.ADL2_Main_Control_Destroy(context)
        except Exception:
            pass
        return [], None

    if not candidates:
        try:
            adl.ADL2_Main_Control_Destroy(context)
        except Exception:
            pass
        return [], None

    def cleanup() -> None:
        try:
            adl.ADL2_Main_Control_Destroy(context)
        except Exception:
            pass

    return candidates, cleanup


# ---------------------------------------------------------------------------
# Windows LibreHardwareMonitorLib Backend (AMD & Hybrid GPUs via pythonnet)
# ---------------------------------------------------------------------------

def _find_lhm_dll() -> Path | None:
    env_path = os.getenv("LHM_DLL_PATH")
    search_paths: list[Path] = []
    if env_path:
        search_paths.append(Path(env_path))

    src_dir = Path(__file__).resolve().parent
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


def _extract_lhm_metrics(hardware) -> dict[str, int | None]:
    temp_core: int | None = None
    temp_hotspot: int | None = None
    temp_any: int | None = None

    util_core: int | None = None
    util_3d: int | None = None
    util_any: int | None = None

    vram_used: int | None = None
    vram_d3d: int | None = None

    for sensor in hardware.Sensors:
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
        "temp_c": temp_core if temp_core is not None else (temp_hotspot if temp_hotspot is not None else temp_any),
        "util_pct": util_core if util_core is not None else (util_3d if util_3d is not None else util_any),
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
            self._hardware.Update()
            return _extract_lhm_metrics(self._hardware)
        except Exception as exc:
            logger.debug("LHM metric update failed for %s: %s", self.name, exc)
            return dict(EMPTY_GPU_METRICS)

    def close(self) -> None:
        try:
            self._computer.Close()
        except Exception:
            pass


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

            hw.Update()
            vram_total_mb = 0
            for sensor in hw.Sensors:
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
    except Exception:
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


# ---------------------------------------------------------------------------
# Factory & Priority Selection
# ---------------------------------------------------------------------------

def _vendor_priority(vendor: str) -> int:
    if vendor == "nvidia":
        return 2
    if vendor == "amd":
        return 2
    return 1  # intel or others


def create_gpu_monitor(preferred_backend: str | None = None) -> GpuMonitor | None:
    """Discover available GPUs across backends and select the best match.

    preferred_backend: 'auto' (default), 'nvidia', 'amd', or 'none'.
    """
    mode = (preferred_backend or os.getenv("GPU_BACKEND", "auto")).strip().lower()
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

    if mode in ("auto", "nvidia", "amd"):
        lhm_cands, lhm_cleanup = _discover_lhm()
        if mode in ("nvidia", "amd"):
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
    logger.debug(
        "Selected GPU %s (%s/%s, discrete=%s, vram=%dMB) out of %d candidate(s)",
        winner.name,
        winner.vendor,
        winner.backend,
        winner.is_discrete,
        winner.vram_total_mb,
        len(candidates),
    )
    for backend_name, cleanup_fn in cleanups.items():
        if backend_name != winner.backend:
            cleanup_fn()

    return winner.open_monitor()
