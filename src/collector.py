import os
from random import sample
import time
from datetime import datetime, timezone

import psutil
import psycopg
from dotenv import load_dotenv
from psycopg.types.json import Jsonb

load_dotenv()

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://postgres:changeme@127.0.0.1:5432/telemetry",
)
INTERVAL_SEC = int(os.getenv("SAMPLE_INTERVAL_SEC", 10))
GPU_TEMP_ALERT_C = int(os.getenv("GPU_TEMP_ALERT_C", 80))
ALERT_COOLDOWN_SEC = int(os.getenv("ALERT_COOLDOWN_SEC", 300))

try:
    import pynvml

    pynvml.nvmlInit()
    GPU_HANDLE = pynvml.nvmlDeviceGetHandleByIndex(0)
except Exception:
    pynvml = None
    GPU_HANDLE = None

def read_gpu_metrics() -> dict:
    if not GPU_HANDLE:
        return {"temp_c": None, "util_pct": None, "vram_used_mb": None}
    try:
        temp = pynvml.nvmlDeviceGetTemperature(GPU_HANDLE, 
                                               pynvml.NVML_TEMPERATURE_GPU)
        util = pynvml.nvmlDeviceGetUtilizationRates(GPU_HANDLE).gpu
        mem = pynvml.nvmlDeviceGetMemoryInfo(GPU_HANDLE)
        return {
            "temp_c": int(temp),
            "util_pct": int(util),
            "vram_used_mb": int(mem.used // (1024 * 1024))
        }
    except Exception:
        return {"temp_c": None, "util_pct": None, "vram_used_mb": None}

def get_top_process() -> str | None:
    top_name = None
    top_mem = -1
    for proc in psutil.process_iter(['name', 'memory_info']):
        try:
            mem_info = proc.info.get('memory_info')
            if mem_info is None:
                continue
            mem = mem_info.rss
            if mem > top_mem:
                top_mem = mem
                top_name = proc.info['name']
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return top_name

def collect_sample(prev_net, elapsed: float) -> tuple[dict, object]:
    curr_net = psutil.net_io_counters()
    down_kbps = int(((curr_net.bytes_recv - prev_net.bytes_recv) * 8) / (elapsed * 1000))
    up_kbps = int(((curr_net.bytes_sent - prev_net.bytes_sent) * 8) / (elapsed * 1000))

    gpu = read_gpu_metrics()
    sample = {
        "recorded_at": datetime.now(timezone.utc),
        "cpu_pct" : float(psutil.cpu_percent(interval=None)),
        "ram_used_mb" : int(psutil.virtual_memory().used // (1024 * 1024)),
        "gpu_temp_c" : gpu["temp_c"],
        "gpu_util_pct" : gpu["util_pct"],
        "vram_used_mb" : gpu["vram_used_mb"],
        "net_down_kbps" : max(0, down_kbps),
        "net_up_kbps" : max(0, up_kbps),
        "top_process" : get_top_process(),
    }
    return sample, curr_net

def main() -> None:
    print(f"Starting collector (interval={INTERVAL_SEC}s, gpu={bool(GPU_HANDLE)})...")
    psutil.cpu_percent(interval=None)  # Initialize CPU percent measurement
    prev_net = psutil.net_io_counters()
    prev_time = time.monotonic()
    last_temp_alert = 0.0

    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        try:
            while True:
                time.sleep(INTERVAL_SEC)
                now_mono = time.monotonic()
                elapsed = max(0.1, now_mono - prev_time)

                sample, prev_net = collect_sample(prev_net, elapsed)
                prev_time = now_mono

                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO telemetry_samples (
                            recorded_at, cpu_pct, ram_used_mb,
                            gpu_temp_c, gpu_util_pct, vram_used_mb,
                            net_down_kbps, net_up_kbps, top_process
                        )
                        VALUES (
                            %(recorded_at)s, %(cpu_pct)s, %(ram_used_mb)s,
                            %(gpu_temp_c)s, %(gpu_util_pct)s, %(vram_used_mb)s,
                            %(net_down_kbps)s, %(net_up_kbps)s, %(top_process)s
                        )
                        """,
                        sample,
                    )

                    # Log high-temperature event with cooldown
                    gpu_temp = sample["gpu_temp_c"]
                    if (
                        gpu_temp is not None
                        and gpu_temp >= GPU_TEMP_ALERT_C
                        and (now_mono - last_temp_alert) >= ALERT_COOLDOWN_SEC
                    ):
                        cur.execute(
                            """
                            INSERT INTO system_events (event_type, severity, message, context)
                            VALUES (%s, %s, %s, %s)
                            """,
                            (
                                "temp_spike",
                                "warning",
                                f"GPU temperature reached: {gpu_temp}°C",
                                Jsonb(
                                    {
                                        "gpu_temp_c": gpu_temp,
                                        "gpu_util_pct": sample["gpu_util_pct"],
                                        "top_process": sample["top_process"],
                                    }
                                )
                            )
                        )
                        last_temp_alert = now_mono

                print(
                    f"[{sample['recorded_at'].strftime('%H:%M:%S')}] "
                    f"CPU={sample['cpu_pct']:4.1f}% | "
                    f"RAM={sample['ram_used_mb']} MB | "
                    f"GPU={sample['gpu_temp_c']} C ({sample['gpu_util_pct']}%) | "
                    f"Down={sample['net_down_kbps']} kbps | "
                    f"Top={sample['top_process']}"
                )
        except KeyboardInterrupt:
            print("Collector stopped by user.")
        finally:
            if pynvml:
                pynvml.nvmlShutdown()
                
if __name__ == "__main__":
    main()
