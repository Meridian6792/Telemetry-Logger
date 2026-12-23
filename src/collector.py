import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil
from dotenv import load_dotenv

try:
    from src.db import DEFAULT_DB_PATH, connect_db, insert_event, insert_sample
    from src.gpu_monitor import EMPTY_GPU_METRICS, GpuMonitor, create_gpu_monitor
except ImportError:
    from db import DEFAULT_DB_PATH, connect_db, insert_event, insert_sample
    from gpu_monitor import EMPTY_GPU_METRICS, GpuMonitor, create_gpu_monitor

load_dotenv()

DB_PATH = os.getenv("DB_PATH", DEFAULT_DB_PATH)
INTERVAL_SEC = int(os.getenv("SAMPLE_INTERVAL_SEC", 10))
GPU_TEMP_ALERT_C = int(os.getenv("GPU_TEMP_ALERT_C", 80))
ALERT_COOLDOWN_SEC = int(os.getenv("ALERT_COOLDOWN_SEC", 300))


def resolve_pid_file(db_path: str | Path = DB_PATH) -> Path | None:
    """Return the PID file path used for single-instance detection."""
    override = os.getenv("COLLECTOR_PID_FILE")
    if override is not None:
        cleaned = override.strip()
        return Path(cleaned) if cleaned else None
    if str(db_path) == ":memory:":
        return None
    return Path(db_path).parent / "collector.pid"


def _is_collector_pid_alive(pid: int) -> bool:
    """Check whether `pid` refers to a live process (avoiding obvious PID reuse)."""
    if pid <= 0 or pid == os.getpid():
        return False
    if not psutil.pid_exists(pid):
        return False
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        cmdline = proc.cmdline()
        if cmdline and not any("collector" in part.lower() for part in cmdline):
            return False
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        # Process exists, cannot inspect cmdline; conservatively assume alive
        return True
    return True


def acquire_pid_file(pid_file: Path | None) -> int | None:
    """Claim `pid_file` for this process.

    Returns the conflicting live PID if another collector is already running,
    otherwise writes our PID and returns None.
    """
    if pid_file is None:
        return None
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    if pid_file.is_file():
        try:
            existing_pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            existing_pid = None
        if existing_pid is not None and _is_collector_pid_alive(existing_pid):
            return existing_pid
    pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
    return None


def release_pid_file(pid_file: Path | None) -> None:
    """Remove `pid_file` if it still belongs to the current process."""
    if pid_file is None or not pid_file.is_file():
        return
    try:
        recorded = int(pid_file.read_text(encoding="utf-8").strip())
        if recorded == os.getpid():
            pid_file.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def install_shutdown_handlers(stop_event: threading.Event) -> None:
    """Register OS signal handlers and optional stdin-EOF watcher for clean shutdown."""
    def _handle_signal(_signum, _frame) -> None:
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except (OSError, ValueError):
                pass

    if os.getenv("TELEMETRY_STOP_ON_STDIN_EOF", "").strip().lower() in ("1", "true", "yes"):
        def _watch_stdin() -> None:
            try:
                for line in sys.stdin:
                    if line.strip().lower() in ("stop", "quit", "exit"):
                        break
            except Exception:
                pass
            finally:
                stop_event.set()

        watcher = threading.Thread(target=_watch_stdin, name="stdin-shutdown-watcher", daemon=True)
        watcher.start()


def read_gpu_metrics(gpu_monitor: GpuMonitor | None) -> dict[str, int | None]:
    if not gpu_monitor:
        return dict(EMPTY_GPU_METRICS)
    return gpu_monitor.read_metrics()


def get_top_process() -> str | None:
    top_name = None
    top_mem = -1
    for proc in psutil.process_iter(["name", "memory_info"]):
        try:
            mem_info = proc.info.get("memory_info")
            if mem_info is None:
                continue
            mem = mem_info.rss
            if mem > top_mem:
                top_mem = mem
                top_name = proc.info["name"]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return top_name


def collect_sample(
    prev_net, elapsed: float, gpu_monitor: GpuMonitor | None = None
) -> tuple[dict, object]:
    curr_net = psutil.net_io_counters()
    down_kbps = int(((curr_net.bytes_recv - prev_net.bytes_recv) * 8) / (elapsed * 1000))
    up_kbps = int(((curr_net.bytes_sent - prev_net.bytes_sent) * 8) / (elapsed * 1000))

    gpu = read_gpu_metrics(gpu_monitor)
    sample = {
        "recorded_at": datetime.now(timezone.utc),
        "cpu_pct": float(psutil.cpu_percent(interval=None)),
        "ram_used_mb": int(psutil.virtual_memory().used // (1024 * 1024)),
        "gpu_temp_c": gpu["temp_c"],
        "gpu_util_pct": gpu["util_pct"],
        "vram_used_mb": gpu["vram_used_mb"],
        "net_down_kbps": max(0, down_kbps),
        "net_up_kbps": max(0, up_kbps),
        "top_process": get_top_process(),
    }
    return sample, curr_net


def main() -> None:
    pid_file = resolve_pid_file(DB_PATH)
    conflict_pid = acquire_pid_file(pid_file)
    if conflict_pid is not None:
        print(
            f"Another collector instance is already running (PID {conflict_pid}).",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(1)

    stop_event = threading.Event()
    install_shutdown_handlers(stop_event)

    gpu_monitor = None
    conn = None
    try:
        gpu_monitor = create_gpu_monitor()
        if gpu_monitor:
            gpu_tier = "dGPU" if gpu_monitor.is_discrete else "iGPU"
            gpu_desc = f"{gpu_monitor.name} [{gpu_monitor.vendor}/{gpu_monitor.backend}, {gpu_tier}]"
        else:
            gpu_desc = "disabled/not found"

        print(f"Starting collector (interval={INTERVAL_SEC}s, db={DB_PATH}, gpu={gpu_desc})...", flush=True)
        psutil.cpu_percent(interval=None)  # Initialize CPU percent measurement
        prev_net = psutil.net_io_counters()
        prev_time = time.monotonic()
        last_temp_alert = 0.0

        conn = connect_db(DB_PATH)
        while not stop_event.wait(timeout=INTERVAL_SEC):
            now_mono = time.monotonic()
            elapsed = max(0.1, now_mono - prev_time)

            sample, prev_net = collect_sample(prev_net, elapsed, gpu_monitor)
            prev_time = now_mono

            insert_sample(conn, sample)

            # Log high-temperature event with cooldown
            gpu_temp = sample["gpu_temp_c"]
            if (
                gpu_temp is not None
                and gpu_temp >= GPU_TEMP_ALERT_C
                and (now_mono - last_temp_alert) >= ALERT_COOLDOWN_SEC
            ):
                insert_event(
                    conn,
                    event_type="temp_spike",
                    severity="warning",
                    message=f"GPU temperature reached: {gpu_temp}°C",
                    context={
                        "gpu_temp_c": gpu_temp,
                        "gpu_util_pct": sample["gpu_util_pct"],
                        "top_process": sample["top_process"],
                    },
                    occurred_at=sample["recorded_at"],
                )
                last_temp_alert = now_mono

            print(
                f"[{sample['recorded_at'].strftime('%H:%M:%S')}] "
                f"CPU={sample['cpu_pct']:4.1f}% | "
                f"RAM={sample['ram_used_mb']} MB | "
                f"GPU={sample['gpu_temp_c']} C ({sample['gpu_util_pct']}%) | "
                f"Down={sample['net_down_kbps']} kbps | "
                f"Top={sample['top_process']}",
                flush=True,
            )
    except KeyboardInterrupt:
        pass
    finally:
        print("Collector stopped cleanly.", flush=True)
        if conn is not None:
            conn.close()
        if gpu_monitor is not None:
            gpu_monitor.close()
        release_pid_file(pid_file)


if __name__ == "__main__":
    main()
