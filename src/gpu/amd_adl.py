"""Windows AMD ADL2 backend (native atiadlxx.dll bundled with AMD drivers)."""

from __future__ import annotations

import logging
import platform
from typing import Callable

from src.gpu.base import _Candidate, classify_gpu_is_discrete

logger = logging.getLogger(__name__)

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
            except Exception as exc:
                logger.debug("ADL2 context destroy failed: %s", exc)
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
                name = (
                    f"AMD GPU (bus {info.iBusNumber}:{info.iDeviceNumber}.{info.iFunctionNumber})"
                )

            vram_total_mb = 0
            if hasattr(adl, "ADL2_Adapter_MemoryInfo_Get"):
                mem_info = ADLMemoryInfo()
                if (
                    adl.ADL2_Adapter_MemoryInfo_Get(
                        context, info.iAdapterIndex, ctypes.byref(mem_info)
                    )
                    == _ADL_OK
                ):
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
    except Exception as exc:
        logger.debug("ADL2 device enumeration failed: %s", exc)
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
