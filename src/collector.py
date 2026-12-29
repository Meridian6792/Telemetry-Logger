"""System telemetry collector that periodically samples metrics into SQLite."""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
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

logger = logging.getLogger("telemetry.collector")


@dataclass(frozen=True)
class CollectorConfig:
    db_path: str = DEFAULT_DB_PATH
    interval_sec: int = 10
    gpu_temp_alert_c: int = 80
    alert_cooldown_sec: int = 300
    log_level: str = "INFO"
    log_file: str | None = None


def _parse_int_env(
    name: str,
    default: int,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def load_config() -> CollectorConfig:
    """Load and validate collector settings from environment variables."""
    db_path = (os.getenv("DB_PATH") or DEFAULT_DB_PATH).strip()
    if not db_path:
        raise ValueError("DB_PATH must not be empty")

    interval_sec = _parse_int_env("SAMPLE_INTERVAL_SEC", 10, min_value=1, max_value=86400)
    gpu_temp_alert_c = _parse_int_env("GPU_TEMP_ALERT_C", 80, min_value=1, max_value=150)
    alert_cooldown_sec = _parse_int_env("ALERT_COOLDOWN_SEC", 300, min_value=0)

    log_level = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()
    if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ValueError(
            f"LOG_LEVEL must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL; got {log_level!r}"
        )

    raw_log_file = os.getenv("LOG_FILE")
    log_file = raw_log_file.strip() if raw_log_file and raw_log_file.strip() else None

    return CollectorConfig(
        db_path=db_path,
        interval_sec=interval_sec,
        gpu_temp_alert_c=gpu_temp_alert_c,
        alert_cooldown_sec=alert_cooldown_sec,
        log_level=log_level,
        log_file=log_file,
    )


def configure_logging(level: str = "INFO", log_file: str | None = None) -> None:
    """Configure structured logging for collector and GPU monitor modules."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))

    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s %(levelname)-8s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=handlers,
        force=True,
    )


def should_emit_temp_alert(
    gpu_temp_c: int | None,
    threshold_c: int,
    now_mono: float,
    last_alert_mono: float | None,
    cooldown_sec: float,
) -> bool:
    """Return True if GPU temp breaches threshold and cooldown has elapsed."""
    if gpu_temp_c is None or gpu_temp_c < threshold_c:
        return False
    if last_alert_mono is None:
        return True
    return (now_mono - last_alert_mono) >= cooldown_sec


def compute_next_tick(now_mono: float, next_tick: float, interval_sec: float) -> float:
    """Advance the monotonic schedule without accumulating sampling drift.

    If execution fell behind by more than a full interval (e.g. after system sleep),
    resync relative to now_mono rather than firing back-to-back catch-up samples.
    """
    updated = next_tick + interval_sec
    if updated <= now_mono:
        return now_mono + interval_sec
    return updated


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
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return top_name


def collect_sample(
    prev_net, elapsed: float, gpu_monitor: GpuMonitor | None = None
) -> tuple[dict, object | None]:
    curr_net = psutil.net_io_counters()
    if curr_net is not None and prev_net is not None and elapsed > 0:
        down_kbps: int | None = max(
            0, int(((curr_net.bytes_recv - prev_net.bytes_recv) * 8) / (elapsed * 1000))
        )
        up_kbps: int | None = max(
            0, int(((curr_net.bytes_sent - prev_net.bytes_sent) * 8) / (elapsed * 1000))
        )
    else:
        down_kbps = None
        up_kbps = None

    gpu = read_gpu_metrics(gpu_monitor)
    sample = {
        "recorded_at": datetime.now(timezone.utc),
        "cpu_pct": float(psutil.cpu_percent(interval=None)),
        "ram_used_mb": int(psutil.virtual_memory().used // (1024 * 1024)),
        "gpu_temp_c": gpu["temp_c"],
        "gpu_util_pct": gpu["util_pct"],
        "vram_used_mb": gpu["vram_used_mb"],
        "net_down_kbps": down_kbps,
        "net_up_kbps": up_kbps,
        "top_process": get_top_process(),
    }
    return sample, curr_net


def main() -> None:
    try:
        config = load_config()
    except ValueError as exc:
        configure_logging("ERROR")
        logger.error("Invalid configuration: %s", exc)
        sys.exit(2)

    configure_logging(config.log_level, config.log_file)

    gpu_monitor = create_gpu_monitor()
    if gpu_monitor:
        gpu_tier = "dGPU" if gpu_monitor.is_discrete else "iGPU"
        gpu_desc = f"{gpu_monitor.name} [{gpu_monitor.vendor}/{gpu_monitor.backend}, {gpu_tier}]"
    else:
        gpu_desc = "disabled/not found"

    logger.info(
        "Starting collector (interval=%ss, db=%s, alert=%sC, cooldown=%ss, gpu=%s)",
        config.interval_sec,
        config.db_path,
        config.gpu_temp_alert_c,
        config.alert_cooldown_sec,
        gpu_desc,
    )

    psutil.cpu_percent(interval=None)  # Initialize CPU percent measurement
    prev_net = psutil.net_io_counters()
    prev_time = time.monotonic()
    next_tick = prev_time + config.interval_sec
    last_temp_alert: float | None = None

    conn = connect_db(config.db_path)
    try:
        while True:
            sleep_for = next_tick - time.monotonic()
            if sleep_for > 0:
                time.sleep(sleep_for)

            now_mono = time.monotonic()
            elapsed = max(0.1, now_mono - prev_time)
            prev_time = now_mono
            next_tick = compute_next_tick(now_mono, next_tick, config.interval_sec)

            try:
                sample, prev_net = collect_sample(prev_net, elapsed, gpu_monitor)
                insert_sample(conn, sample)

                gpu_temp = sample["gpu_temp_c"]
                if should_emit_temp_alert(
                    gpu_temp,
                    config.gpu_temp_alert_c,
                    now_mono,
                    last_temp_alert,
                    config.alert_cooldown_sec,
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
                    logger.warning(
                        "GPU temp alert logged: %sC (threshold=%sC, top=%s)",
                        gpu_temp,
                        config.gpu_temp_alert_c,
                        sample["top_process"],
                    )

                logger.info(
                    "CPU=%4.1f%% | RAM=%s MB | GPU=%s C (%s%%) | Down=%s kbps | Top=%s",
                    sample["cpu_pct"],
                    sample["ram_used_mb"],
                    sample["gpu_temp_c"],
                    sample["gpu_util_pct"],
                    sample["net_down_kbps"],
                    sample["top_process"],
                )
            except sqlite3.Error as exc:
                logger.error("SQLite error during sample write; attempting reconnect: %s", exc)
                try:
                    conn.close()
                except Exception:
                    logger.debug("Error closing failed SQLite connection", exc_info=True)
                try:
                    conn = connect_db(config.db_path)
                except Exception:
                    logger.exception("Failed to reconnect to SQLite database")
            except Exception:
                logger.exception("Unexpected error during telemetry collection cycle")
    except KeyboardInterrupt:
        logger.info("Collector stopped by user.")
    finally:
        try:
            conn.close()
        except Exception:
            logger.debug("Error closing SQLite connection on shutdown", exc_info=True)
        if gpu_monitor:
            gpu_monitor.close()


if __name__ == "__main__":
    main()
