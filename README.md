# Telemetry Logger

A lightweight system telemetry collector that samples CPU, RAM, GPU (NVIDIA and AMD dGPU/iGPU), network I/O, and top-memory process metrics into PostgreSQL (`pgvector/pgvector:pg17`), and logs GPU high-temperature alerts to `system_events`.

## Prerequisites

- **Python 3.10+**
- **Docker** and **Docker Compose**
- *(Optional)* Supported GPU for temperature, utilization, and VRAM metrics:
  - **NVIDIA (Windows / Linux):** NVIDIA drivers (`nvidia-ml-py`)
  - **AMD on Linux:** `amdgpu` kernel driver via `sysfs` (works out of the box), or ROCm `amdsmi` if installed
  - **AMD on Windows:** AMD Adrenalin/Radeon drivers (`atiadlxx.dll` via built-in `ctypes`, works out of the box without extra downloads); optionally supports `LibreHardwareMonitorLib.dll` + `pythonnet` as a fallback via `LHM_DLL_PATH`

> When both a discrete GPU (dGPU) and an integrated GPU (iGPU) are present, `GPU_BACKEND=auto` automatically prioritizes the dGPU and falls back to the iGPU if no dGPU is available.
## Quickstart

### 1. Configure environment variables

Copy the example environment file and adjust credentials/thresholds as needed:

```bash
cp .env.example .env
```

### 2. Start PostgreSQL

```bash
docker compose up -d --wait
```

This starts PostgreSQL 17 with `pgvector` on `127.0.0.1:5432` and initializes the schema from `db/init.sql` (`telemetry_samples`, `system_events`, `daily_digests`, and the `telemetry_reader` role).

### 3. Set up the Python virtual environment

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

### 4. Run the collector

```bash
python src/collector.py
```

Press `Ctrl+C` to stop the collector. To stop the database container:

```bash
docker compose down
```

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `POSTGRES_DB` | `telemetry` | PostgreSQL database name (Docker) |
| `POSTGRES_USER` | `postgres` | PostgreSQL username (Docker) |
| `POSTGRES_PASSWORD` | `changeme` | PostgreSQL password (Docker) |
| `DATABASE_URL` | `postgresql://postgres:changeme@127.0.0.1:5432/telemetry` | Connection string used by `src/collector.py` |
| `SAMPLE_INTERVAL_SEC` | `10` | Seconds between telemetry samples |
| `GPU_TEMP_ALERT_C` | `80` | GPU temperature (°C) threshold for logging a `temp_spike` warning |
| `ALERT_COOLDOWN_SEC` | `300` | Minimum seconds between consecutive GPU temperature alerts |
| `GPU_BACKEND` | `auto` | GPU selection mode: `auto` (dGPU > iGPU), `nvidia`, `amd`, or `none` |
| `LHM_DLL_PATH` | *(unset)* | Optional path to `LibreHardwareMonitorLib.dll` for AMD GPUs on Windows |
