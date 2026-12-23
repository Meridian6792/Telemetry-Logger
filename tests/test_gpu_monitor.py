import platform
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src import gpu_monitor as gm  # noqa: E402


class TestClassification(unittest.TestCase):
    def test_explicit_flag_takes_precedence(self) -> None:
        self.assertTrue(gm.classify_gpu_is_discrete("AMD Radeon(TM) Graphics", 512, True))
        self.assertFalse(gm.classify_gpu_is_discrete("AMD Radeon RX 7900 XTX", 24576, False))

    def test_name_heuristics(self) -> None:
        self.assertFalse(gm.classify_gpu_is_discrete("AMD Radeon(TM) Graphics", 4096))
        self.assertFalse(gm.classify_gpu_is_discrete("AMD Radeon 780M Graphics", 4096))
        self.assertFalse(gm.classify_gpu_is_discrete("AMD Radeon Vega 8", 2048))
        self.assertTrue(gm.classify_gpu_is_discrete("AMD Radeon RX 7800 XT", 16384))
        self.assertTrue(gm.classify_gpu_is_discrete("AMD Radeon RX 6500 XT", 4096))
        self.assertTrue(gm.classify_gpu_is_discrete("NVIDIA GeForce RTX 4070", 12288))

    def test_vram_fallback_when_name_unknown(self) -> None:
        self.assertFalse(gm.classify_gpu_is_discrete("AMD GPU (0000:c4:00.0)", 512))
        self.assertTrue(gm.classify_gpu_is_discrete("AMD GPU (0000:03:00.0)", 8192))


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
    ) -> gm._Candidate:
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

        return gm._Candidate(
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
            patch.object(gm, "_discover_nvml", return_value=([], None)),
            patch.object(gm, "_discover_amdsmi", return_value=([], None)),
            patch.object(gm, "_discover_amd_adl", return_value=([], None)),
            patch.object(gm, "_discover_amd_sysfs", return_value=[igpu, dgpu]),
            patch.object(gm, "_discover_lhm", return_value=([], None)),
        ):
            mon = gm.create_gpu_monitor("auto")

        self.assertIsNotNone(mon)
        assert mon is not None
        self.assertEqual(mon.name, "AMD Radeon RX 7700S")
        self.assertTrue(mon.is_discrete)

    def test_falls_back_to_igpu_when_no_dgpu(self) -> None:
        closed: list[str] = []
        igpu = self._cand("amd", "lhm", "AMD Radeon(TM) Graphics", False, 512, 10, closed)

        with (
            patch.object(gm, "_discover_nvml", return_value=([], None)),
            patch.object(gm, "_discover_amdsmi", return_value=([], None)),
            patch.object(gm, "_discover_amd_adl", return_value=([], None)),
            patch.object(gm, "_discover_amd_sysfs", return_value=[]),
            patch.object(gm, "_discover_lhm", return_value=([igpu], lambda: closed.append("cleanup:lhm"))),
        ):
            mon = gm.create_gpu_monitor("auto")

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
            patch.object(gm, "_discover_nvml", return_value=([nv], lambda: closed.append("cleanup:nvml"))),
            patch.object(gm, "_discover_amdsmi", return_value=([], None)),
            patch.object(gm, "_discover_amd_adl", return_value=([], None)),
            patch.object(gm, "_discover_amd_sysfs", return_value=[]),
            patch.object(gm, "_discover_lhm", return_value=([amd_igpu], lambda: closed.append("cleanup:lhm"))),
        ):
            mon = gm.create_gpu_monitor("auto")

        self.assertIsNotNone(mon)
        assert mon is not None
        self.assertEqual(mon.vendor, "nvidia")
        self.assertIn("cleanup:lhm", closed)
        self.assertNotIn("cleanup:nvml", closed)

    def test_none_mode_disables_gpu(self) -> None:
        self.assertIsNone(gm.create_gpu_monitor("none"))

    def test_breaks_ties_by_larger_vram(self) -> None:
        closed: list[str] = []
        small = self._cand("nvidia", "nvml", "RTX 4060", True, 8192, 30, closed)
        large = self._cand("nvidia", "nvml", "RTX 4090", True, 24576, 30, closed)

        with (
            patch.object(gm, "_discover_nvml", return_value=([small, large], None)),
            patch.object(gm, "_discover_amdsmi", return_value=([], None)),
            patch.object(gm, "_discover_amd_adl", return_value=([], None)),
            patch.object(gm, "_discover_amd_sysfs", return_value=[]),
            patch.object(gm, "_discover_lhm", return_value=([], None)),
        ):
            mon = gm.create_gpu_monitor("auto")

        self.assertIsNotNone(mon)
        assert mon is not None
        self.assertEqual(mon.name, "RTX 4090")


class TestNvmlAndAmdSmiMonitors(unittest.TestCase):
    def test_nvml_monitor_reads_metrics_and_handles_errors(self) -> None:
        closed: list[str] = []

        class FakePynvml:
            NVML_TEMPERATURE_GPU = 0

            def nvmlDeviceGetTemperature(self, _h, _t):
                return 62

            def nvmlDeviceGetUtilizationRates(self, _h):
                return SimpleNamespace(gpu=45)

            def nvmlDeviceGetMemoryInfo(self, _h):
                return SimpleNamespace(used=3072 * 1024 * 1024)

            def nvmlShutdown(self):
                closed.append("shutdown")

        mon = gm.NvmlGpuMonitor(FakePynvml(), "h0", "RTX 4070", True)
        self.assertEqual(
            mon.read_metrics(),
            {"temp_c": 62, "util_pct": 45, "vram_used_mb": 3072},
        )
        mon.close()
        self.assertEqual(closed, ["shutdown"])

        class FailingPynvml:
            NVML_TEMPERATURE_GPU = 0

            def nvmlDeviceGetTemperature(self, _h, _t):
                raise RuntimeError("driver error")

        failing = gm.NvmlGpuMonitor(FailingPynvml(), "h0", "RTX 4070", True)
        self.assertEqual(failing.read_metrics(), gm.EMPTY_GPU_METRICS)

    def test_amdsmi_monitor_converts_millidegrees_and_isolates_failures(self) -> None:
        class FakeAmdSmi:
            class AmdSmiTemperatureType:
                EDGE = 0

            class AmdSmiTemperatureMetric:
                CURRENT = 0

            def amdsmi_get_temp_metric(self, _h, _t, _m):
                return 64000

            def amdsmi_get_gpu_activity(self, _h):
                raise RuntimeError("unsupported")

            def amdsmi_get_gpu_vram_usage(self, _h):
                return {"vram_used": 2048}

            def amdsmi_shut_down(self):
                pass

        mon = gm.AmdSmiGpuMonitor(FakeAmdSmi(), "h0", "RX 7900 XT", True)
        self.assertEqual(
            mon.read_metrics(),
            {"temp_c": 64, "util_pct": None, "vram_used_mb": 2048},
        )

    def test_parse_pci_location_id(self) -> None:
        self.assertEqual(gm._parse_pci_location_id("0000:03:00.0"), (0x03 << 8))
        self.assertEqual(gm._parse_pci_location_id("0000:c4:01.2"), (0xC4 << 8) | (1 << 3) | 2)
        self.assertIsNone(gm._parse_pci_location_id("invalid-bdf"))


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

            is_disc = gm._linux_sysfs_is_discrete(dev, "AMD GPU", 2048, {})
            self.assertFalse(is_disc)

            mon = gm.AmdSysfsGpuMonitor(dev, "AMD GPU", is_disc)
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
        metrics = gm._extract_lhm_metrics(hw)
        self.assertEqual(metrics, {"temp_c": 68, "util_pct": 88, "vram_used_mb": 3584})


class TestAdlBackend(unittest.TestCase):
    def test_adl_monitor_reads_pmlog_and_vram(self) -> None:
        import ctypes

        _, ADLPMLogDataOutput, _ = gm._make_adl_structures()
        destroyed: list[int] = []

        class FakeAdl:
            def ADL2_New_QueryPMLogData_Get(self, _ctx, _idx, out_ptr):
                out = ctypes.cast(out_ptr, ctypes.POINTER(ADLPMLogDataOutput)).contents
                out.sensors[gm._ADL_PMLOG_TEMPERATURE_EDGE].supported = 1
                out.sensors[gm._ADL_PMLOG_TEMPERATURE_EDGE].value = 59
                out.sensors[gm._ADL_PMLOG_INFO_ACTIVITY_GFX].supported = 1
                out.sensors[gm._ADL_PMLOG_INFO_ACTIVITY_GFX].value = 73
                return gm._ADL_OK

            def ADL2_Adapter_VRAMUsage_Get(self, _ctx, _idx, vram_ptr):
                ctypes.cast(vram_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = 1536
                return gm._ADL_OK

            def ADL2_Adapter_DedicatedVRAMUsage_Get(self, _ctx, _idx, vram_ptr):
                return -1

            def ADL2_Main_Control_Destroy(self, ctx):
                destroyed.append(ctx)
                return gm._ADL_OK

        mon = gm.AmdAdlGpuMonitor(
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
        import ctypes

        _, ADLPMLogDataOutput, _ = gm._make_adl_structures()

        class FakeAdlFallback:
            def ADL2_Adapter_VRAMUsage_Get(self, _ctx, _idx, _vram_ptr):
                return -1

            def ADL2_Adapter_DedicatedVRAMUsage_Get(self, _ctx, _idx, vram_ptr):
                ctypes.cast(vram_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = 2048
                return gm._ADL_OK

        mon = gm.AmdAdlGpuMonitor(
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
        self.assertIn(1002, gm._AMD_VENDOR_IDS)
        self.assertIn(0x1002, gm._AMD_VENDOR_IDS)

    @unittest.skipUnless(platform.system() == "Windows", "Windows-only WINFUNCTYPE callback")
    def test_adl_malloc_callback_is_cached(self) -> None:
        cb1 = gm._get_adl_malloc_callback()
        cb2 = gm._get_adl_malloc_callback()
        self.assertIs(cb1, cb2)
        ptr = cb1(64)
        self.assertTrue(ptr)


if __name__ == "__main__":
    unittest.main()
