# Telemetry Logger

A lightweight system telemetry collector that samples CPU, RAM, GPU (NVIDIA and AMD dGPU/iGPU), network I/O, and top-memory process metrics into an embedded **SQLite** database (WAL mode), logs GPU high-temperature alerts to `system_events`, and includes a terminal dashboard in `tui/`.

## Prerequisites

- **Python 3.10+** (uses the built-in `sqlite3` module—no Docker or external database server required)
- *(Optional)* **Rust / Cargo** to build and run the terminal dashboard in `tui/` (embeds SQLite via `rusqlite` `bundled`)
- *(Optional)* Supported GPU for temperature, utilization, and VRAM metrics:
  - **NVIDIA (Windows / Linux):** NVIDIA drivers (`nvidia-ml-py`)
  - **AMD on Linux:** `amdgpu` kernel driver via `sysfs` (works out of the box), or ROCm `amdsmi` if installed
  - **AMD on Windows:** AMD Adrenalin/Radeon drivers (`atiadlxx.dll` via built-in `ctypes`, works out of the box without extra downloads); optionally supports `LibreHardwareMonitorLib.dll` + `pythonnet` as a fallback via `LHM_DLL_PATH`

> When both a discrete GPU (dGPU) and an integrated GPU (iGPU) are present, `GPU_BACKEND=auto` automatically prioritizes the dGPU and falls back to the iGPU if no dGPU is available.

## Quickstart

### 1. Configure environment variables (optional)

Copy the example environment file and adjust paths/thresholds as needed:

```bash
cp .env.example .env
```

### 2. Set up the Python virtual environment

**Linux / macOS:**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**Windows (PowerShell):**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 3. Run the collector

```bash
python src/collector.py
```

The SQLite database (default `data/telemetry.db`) and tables (`telemetry_samples`, `system_events`) are created automatically on first run. Press `Ctrl+C` to stop the collector.

### 4. Run the TUI dashboard (optional)

```bash
cd tui
cargo run --release
```

Press `c` inside the TUI to start/stop the collector, `r` to refresh immediately, `↑`/`↓` to scroll events, and `q` to quit.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `DB_PATH` | `data/telemetry.db` | Path to the local SQLite database file (created automatically) |
| `SAMPLE_INTERVAL_SEC` | `10` | Seconds between telemetry samples |
| `GPU_TEMP_ALERT_C` | `80` | GPU temperature (°C) threshold for logging a `temp_spike` warning |
| `ALERT_COOLDOWN_SEC` | `300` | Minimum seconds between consecutive GPU temperature alerts |
| `GPU_BACKEND` | `auto` | GPU selection mode: `auto` (dGPU > iGPU), `nvidia`, `amd`, or `none` |
| `LOG_LEVEL` | `INFO` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`) |
| `LOG_FILE` | *(unset)* | Optional log file path for collector logs |
| `LHM_DLL_PATH` | *(unset)* | Optional path to `LibreHardwareMonitorLib.dll` for AMD GPUs on Windows |
