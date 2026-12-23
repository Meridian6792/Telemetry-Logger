import ctypes
import platform
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.gpu import amd_adl, amd_sysfs, base, lhm, nvml, selector


class TestClassification(unittest.TestCase):
    def test_explicit_flag_takes_precedence(self) -> None:
        self.assertTrue(base.classify_gpu_is_discrete("AMD Radeon(TM) Graphics", 512, True))
        self.assertFalse(base.classify_gpu_is_discrete("AMD Radeon RX 7900 XTX", 24576, False))

    def test_name_heuristics(self) -> None:
        self.assertFalse(base.classify_gpu_is_discrete("AMD Radeon(TM) Graphics", 4096))
        self.assertFalse(base.classify_gpu_is_discrete("AMD Radeon 780M Graphics", 4096))
        self.assertFalse(base.classify_gpu_is_discrete("AMD Radeon Vega 8", 2048))
        self.assertTrue(base.classify_gpu_is_discrete("AMD Radeon RX 7800 XT", 16384))
        self.assertTrue(base.classify_gpu_is_discrete("AMD Radeon RX 6500 XT", 4096))
        self.assertTrue(base.classify_gpu_is_discrete("NVIDIA GeForce RTX 4070", 12288))

    def test_vram_fallback_when_name_unknown(self) -> None:
        self.assertFalse(base.classify_gpu_is_discrete("AMD GPU (0000:c4:00.0)", 512))
        self.assertTrue(base.classify_gpu_is_discrete("AMD GPU (0000:03:00.0)", 8192))


class TestPrioritySelection(unittest.TestCase):
    def _cand(
        self,
        vendor: str,
        backend: str,
        name: str,
        is_discrete: bool,
        vram_total_mb: int,
        backend_rank: int,
        tracker: list[str],
    ) -> base._Candidate:
        class DummyMonitor:
            def __init__(self) -> None:
                self.name = name
                self.backend = backend
                self.vendor = vendor
                self.is_discrete = is_discrete

            def read_metrics(self) -> dict[str, int | None]:
                return {"temp_c": 50, "util_pct": 10, "vram_used_mb": 256}

            def close(self) -> None:
                tracker.append(f"close:{backend}:{name}")

        return base._Candidate(
            vendor=vendor,
            backend=backend,
            name=name,
            is_discrete=is_discrete,
            vram_total_mb=vram_total_mb,
            backend_rank=backend_rank,
            open_monitor=DummyMonitor,
        )

    def test_prefers_amd_dgpu_over_amd_igpu(self) -> None:
        closed: list[str] = []
        igpu = self._cand("amd", "sysfs", "AMD Radeon 780M", False, 2048, 20, closed)
        dgpu = self._cand("amd", "sysfs", "AMD Radeon RX 7700S", True, 8192, 20, closed)

        with (
            patch.object(selector, "_discover_nvml", return_value=([], None)),
            patch.object(selector, "_discover_amdsmi", return_value=([], None)),
            patch.object(selector, "_discover_amd_adl", return_value=([], None)),
            patch.object(selector, "_discover_amd_sysfs", return_value=[igpu, dgpu]),
            patch.object(selector, "_discover_lhm", return_value=([], None)),
        ):
            mon = selector.create_gpu_monitor("auto")

        self.assertIsNotNone(mon)
        assert mon is not None
        self.assertEqual(mon.name, "AMD Radeon RX 7700S")
        self.assertTrue(mon.is_discrete)

    def test_falls_back_to_igpu_when_no_dgpu(self) -> None:
        closed: list[str] = []
        igpu = self._cand("amd", "lhm", "AMD Radeon(TM) Graphics", False, 512, 10, closed)

        with (
            patch.object(selector, "_discover_nvml", return_value=([], None)),
            patch.object(selector, "_discover_amdsmi", return_value=([], None)),
            patch.object(selector, "_discover_amd_adl", return_value=([], None)),
            patch.object(selector, "_discover_amd_sysfs", return_value=[]),
            patch.object(
                selector,
                "_discover_lhm",
                return_value=([igpu], lambda: closed.append("cleanup:lhm")),
            ),
        ):
            mon = selector.create_gpu_monitor("auto")

        self.assertIsNotNone(mon)
        assert mon is not None
        self.assertEqual(mon.name, "AMD Radeon(TM) Graphics")
        self.assertFalse(mon.is_discrete)
        self.assertEqual(closed, [])
        mon.close()
        self.assertEqual(closed, ["close:lhm:AMD Radeon(TM) Graphics"])

    def test_prefers_nvidia_dgpu_over_amd_igpu_and_cleans_up_unused(self) -> None:
        closed: list[str] = []
        nv = self._cand("nvidia", "nvml", "NVIDIA GeForce RTX 4060", True, 8192, 30, closed)
        amd_igpu = self._cand("amd", "lhm", "AMD Radeon 780M", False, 512, 10, closed)

        with (
            patch.object(
                selector,
                "_discover_nvml",
                return_value=([nv], lambda: closed.append("cleanup:nvml")),
            ),
            patch.object(selector, "_discover_amdsmi", return_value=([], None)),
            patch.object(selector, "_discover_amd_adl", return_value=([], None)),
            patch.object(selector, "_discover_amd_sysfs", return_value=[]),
            patch.object(
                selector,
                "_discover_lhm",
                return_value=([amd_igpu], lambda: closed.append("cleanup:lhm")),
            ),
        ):
            mon = selector.create_gpu_monitor("auto")

        self.assertIsNotNone(mon)
        assert mon is not None
        self.assertEqual(mon.vendor, "nvidia")
        self.assertIn("cleanup:lhm", closed)
        self.assertNotIn("cleanup:nvml", closed)

    def test_none_mode_disables_gpu(self) -> None:
        self.assertIsNone(selector.create_gpu_monitor("none"))

    def test_unknown_backend_logs_warning_and_returns_none(self) -> None:
        with self.assertLogs(selector.logger.name, level="WARNING") as logs:
            mon = selector.create_gpu_monitor("nvida")
        self.assertIsNone(mon)
        self.assertTrue(any("Unknown GPU_BACKEND" in msg for msg in logs.output))

    def test_intel_backend_selects_intel_lhm_candidate(self) -> None:
        closed: list[str] = []
        amd = self._cand("amd", "lhm", "AMD Radeon RX 7800 XT", True, 16384, 10, closed)
        intel = self._cand("intel", "lhm", "Intel Arc A770", True, 16384, 10, closed)

        with patch.object(
            selector,
            "_discover_lhm",
            return_value=([amd, intel], lambda: closed.append("cleanup:lhm")),
        ):
            mon = selector.create_gpu_monitor("intel")

        self.assertIsNotNone(mon)
        assert mon is not None
        self.assertEqual(mon.vendor, "intel")
        self.assertEqual(mon.name, "Intel Arc A770")


class TestNvmlBackend(unittest.TestCase):
    def test_nvml_isolates_per_metric_errors(self) -> None:
        class PartialPynvml:
            NVML_TEMPERATURE_GPU = 0

            def nvmlDeviceGetTemperature(self, _handle, _sensor):
                return 68

            def nvmlDeviceGetUtilizationRates(self, _handle):
                raise RuntimeError("NVMLError_NotSupported")

            def nvmlDeviceGetMemoryInfo(self, _handle):
                return SimpleNamespace(used=4096 * 1024 * 1024)

            def nvmlShutdown(self):
                pass

        mon = nvml.NvmlGpuMonitor(PartialPynvml(), handle="h0", name="RTX 4070", is_discrete=True)
        self.assertEqual(
            mon.read_metrics(),
            {"temp_c": 68, "util_pct": None, "vram_used_mb": 4096},
        )


class TestSysfsReader(unittest.TestCase):
    def test_amd_sysfs_reads_temp_util_vram_and_igpu_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = Path(tmp) / "card0" / "device"
            hwmon = dev / "hwmon" / "hwmon2"
            hwmon.mkdir(parents=True)
            (dev / "vendor").write_text("0x1002\n", encoding="utf-8")
            (dev / "gpu_type").write_text("integrated\n", encoding="utf-8")
            (dev / "gpu_busy_percent").write_text("42\n", encoding="utf-8")
            (dev / "mem_info_vram_used").write_text(str(512 * 1024 * 1024) + "\n", encoding="utf-8")
            (hwmon / "temp1_label").write_text("edge\n", encoding="utf-8")
            (hwmon / "temp1_input").write_text("61500\n", encoding="utf-8")

            is_disc = amd_sysfs._linux_sysfs_is_discrete(dev, "AMD GPU", 2048, {})
            self.assertFalse(is_disc)

            mon = amd_sysfs.AmdSysfsGpuMonitor(dev, "AMD GPU", is_disc)
            self.assertEqual(
                mon.read_metrics(),
                {"temp_c": 61, "util_pct": 42, "vram_used_mb": 512},
            )


class TestLhmSensorExtraction(unittest.TestCase):
    def test_extracts_lhm_units_correctly(self) -> None:
        hw = SimpleNamespace(
            Sensors=[
                SimpleNamespace(SensorType="Temperature", Name="GPU Core", Value=67.6),
                SimpleNamespace(SensorType="Temperature", Name="GPU Hot Spot", Value=82.0),
                SimpleNamespace(SensorType="Load", Name="GPU Core", Value=88.4),
                SimpleNamespace(SensorType="Data", Name="GPU Memory Used", Value=3.5),
            ]
        )
        metrics = lhm._extract_lhm_metrics(hw)
        self.assertEqual(metrics, {"temp_c": 68, "util_pct": 88, "vram_used_mb": 3584})

    def test_extracts_sensors_from_subhardware(self) -> None:
        sub = SimpleNamespace(
            Sensors=[
                SimpleNamespace(SensorType="Temperature", Name="GPU Core", Value=71.2),
                SimpleNamespace(SensorType="SmallData", Name="GPU Memory Used", Value=2048.0),
            ],
            SubHardware=[],
        )
        hw = SimpleNamespace(
            Sensors=[SimpleNamespace(SensorType="Load", Name="GPU Core", Value=55.0)],
            SubHardware=[sub],
        )
        metrics = lhm._extract_lhm_metrics(hw)
        self.assertEqual(metrics, {"temp_c": 71, "util_pct": 55, "vram_used_mb": 2048})


class TestAdlBackend(unittest.TestCase):
    def test_adl_monitor_reads_pmlog_and_vram(self) -> None:
        _, ADLPMLogDataOutput, _ = amd_adl._make_adl_structures()
        destroyed: list[int] = []

        class FakeAdl:
            def ADL2_New_QueryPMLogData_Get(self, _ctx, _idx, out_ptr):
                out = ctypes.cast(out_ptr, ctypes.POINTER(ADLPMLogDataOutput)).contents
                out.sensors[amd_adl._ADL_PMLOG_TEMPERATURE_EDGE].supported = 1
                out.sensors[amd_adl._ADL_PMLOG_TEMPERATURE_EDGE].value = 59
                out.sensors[amd_adl._ADL_PMLOG_INFO_ACTIVITY_GFX].supported = 1
                out.sensors[amd_adl._ADL_PMLOG_INFO_ACTIVITY_GFX].value = 73
                return amd_adl._ADL_OK

            def ADL2_Adapter_VRAMUsage_Get(self, _ctx, _idx, vram_ptr):
                ctypes.cast(vram_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = 1536
                return amd_adl._ADL_OK

            def ADL2_Adapter_DedicatedVRAMUsage_Get(self, _ctx, _idx, vram_ptr):
                return -1

            def ADL2_Main_Control_Destroy(self, ctx):
                destroyed.append(ctx)
                return amd_adl._ADL_OK

        mon = amd_adl.AmdAdlGpuMonitor(
            FakeAdl(),
            context=123,
            adapter_index=0,
            name="AMD Radeon RX 7800 XT",
            is_discrete=True,
            pmlog_cls=ADLPMLogDataOutput,
        )
        self.assertEqual(
            mon.read_metrics(),
            {"temp_c": 59, "util_pct": 73, "vram_used_mb": 1536},
        )
        mon.close()
        self.assertEqual(destroyed, [123])

    def test_adl_monitor_falls_back_to_dedicated_vram_usage(self) -> None:
        _, ADLPMLogDataOutput, _ = amd_adl._make_adl_structures()

        class FakeAdlFallback:
            def ADL2_Adapter_VRAMUsage_Get(self, _ctx, _idx, _vram_ptr):
                return -1

            def ADL2_Adapter_DedicatedVRAMUsage_Get(self, _ctx, _idx, vram_ptr):
                ctypes.cast(vram_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = 2048
                return amd_adl._ADL_OK

        mon = amd_adl.AmdAdlGpuMonitor(
            FakeAdlFallback(),
            context=1,
            adapter_index=0,
            name="AMD Radeon Graphics",
            is_discrete=False,
            pmlog_cls=ADLPMLogDataOutput,
        )
        self.assertEqual(
            mon.read_metrics(),
            {"temp_c": None, "util_pct": None, "vram_used_mb": 2048},
        )

    def test_amd_vendor_ids_include_decimal_and_hex(self) -> None:
        self.assertIn(1002, amd_adl._AMD_VENDOR_IDS)
        self.assertIn(0x1002, amd_adl._AMD_VENDOR_IDS)

    @unittest.skipUnless(platform.system() == "Windows", "Windows-only WINFUNCTYPE callback")
    def test_adl_malloc_callback_is_cached(self) -> None:
        cb1 = amd_adl._get_adl_malloc_callback()
        cb2 = amd_adl._get_adl_malloc_callback()
        self.assertIs(cb1, cb2)
        ptr = cb1(64)
        self.assertTrue(ptr)


if __name__ == "__main__":
    unittest.main()
