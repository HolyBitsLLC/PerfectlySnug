# Sleep Controller & Data Logger — Operations Notes

> Sanitized. All host addresses, credentials, account names, and site-specific
> identifiers have been replaced with placeholders. Substitute your own values
> for `<ha-host>`, `<db-host>`, `<user>`, `<ssid>`, and `<db-password>` when
> deploying.

## What's working
- **Sleep controller v3** deployed and running on the Home Assistant host
  (`<ha-host>`)
  - 42 tests passing, AppDaemon auto-reloads on file change
  - Logs to InfluxDB (db: `perfectly_snug`) AND PostgreSQL (db: `sleepdata`)
  - Deploy: `scp appdaemon/sleep_controller_v3.py appdaemon/apps.yaml root@<ha-host>:/addon_configs/a0d7b954_appdaemon/apps/`
  - Tests: `.venv/bin/python -m pytest tests/test_controller_v3.py -v`

### Controller behavior (current)
- **Static baseline**: bedtime=-8, sleep=-6, wake=-5
- **Multi-night learning**: EMA (alpha=0.3) stored as floats, rounded when applied
- **Ambient compensation**: uses a configurable room temp sensor (not the topper's
  built-in "ambient" sensor, which reads mattress heat)
- **Manual overrides**: recorded as data points for learning, no hard clamps or
  persistent offsets
- **Deadband**: setting only changes if the computed value differs by >=2 from
  current (prevents thrashing)
- **Cooldown**: minimum 15 min between setting changes (respects topper thermal lag)
- **Hot safety**: body >85 F for 2+ cycles = cool by 1 (bypasses deadband/cooldown)
- **Kill switch**: 3+ manual changes in 20s = manual mode for the night
- **Auto-restart**: if the topper's 10h timer expires but the body is still in
  bed, restart
- **State persistence**: survives AppDaemon restarts mid-night

### Configurable via `apps.yaml`
```yaml
sleep_controller:
  module: sleep_controller_v3
  class: SleepController
  room_temp_entity: sensor.example_room_temperature
  postgres_host: <db-host>
```

### PostgreSQL data logging
- **controller_readings**: every 5-min cycle — body sensors, room temp, setting,
  phase, action, override delta
- **nightly_summary**: end-of-night — duration, settings, body avg, override count
- **Query last night**: `SELECT ts, phase, body_avg_f, room_temp_f, setting, action FROM controller_readings WHERE ts > NOW() - INTERVAL '12 hours' ORDER BY ts;`
- **psycopg2-binary** installed in the AppDaemon add-on `python_packages`

### Bugs fixed
1. **_load_state was broken** — read the saved state file but discarded the data
   and created fresh state. Now properly restores with forward-compatible field
   merging.
2. **Setting thrashing** — no deadband or cooldown. One day saw 69 setting
   changes. Added a +/-2 deadband + a 15-min cooldown.
3. **Learning stuck in a rounding trap** — `round(int * 0.7 + int * 0.3)` cannot
   converge. Now stores as float, rounds only when applying.
4. **Topper's "ambient" sensor reads mattress heat** — was reading 80 F when the
   room was 69 F. Swapped to a separate room sensor (configurable).
5. **Override floor/ceiling were hard clamps** — removed entirely. Overrides are
   just learning data points.
6. **Manual override not logged to PostgreSQL** — the override path hit
   `continue` before the PG logging call. Fixed.

## Data logger host — generic single-board computer
- Model: single-board computer on WiFi, ~1 GB RAM
- **SSH:** `ssh <user>@<db-host>` (key auth)
- **Hostname:** `<hostname>`
- **OS:** minimal 32-bit Linux, freshly flashed
- **Shared DHCP reservation** on the router for its MAC -> `<db-host>`

### Network
- **WiFi:** `<ssid>` (2.4 GHz only — the board does not support 5 GHz)
- **No ethernet:** the LAN/USB hub chip throws `hub_ext_port_status err = -71`
  under USB load
- **WiFi chip:** BCM43438 (separate bus from the USB hub, unaffected)

### Known issues / caveats
- **Tailscale exit node blocks local LAN access.** Disable it when working with
  the board: `tailscale set --exit-node=`
- **No USB peripherals.** Keyboard, ethernet, HDMI all stress the failing
  LAN/USB hub chip and cause crashes/freezes
- **Boot failures** were caused by an unplugged ethernet cable (no network),
  then crashes during debugging from keyboard + ethernet-to-host USB load
- **Large SD cards** can fail to enumerate; a smaller card was used instead

### What was wrong (recovery notes)
1. Board was offline because the ethernet cable was unplugged (not a hardware
   failure)
2. Crashes during debugging: USB hub errors from keyboard + ethernet-to-host
   (not the router)
3. WiFi not connecting initially: needed DHCP (`sudo dhclient wlan0`)
4. Network unreachable from the host: Tailscale exit node routing local traffic
   through the VPN
5. Monitor zoomed in: added an HDMI resolution fix to `config.txt`

### What needs to be done once a server is online
1. **Set up swap** (1 GB) as a safety net
2. **Install PostgreSQL**: `sudo apt install postgresql postgresql-contrib`
3. **Create DB**: user=`sleepsync`, pass=`<db-password>`, db=`sleepdata`
   (keep the password in the `PG_PASS`/`DB_PASS` environment variable — never
   commit it)
4. **Run schema**: `config/sleep_schema.sql` + a health_metrics table with
   TIMESTAMPTZ
5. **Enable remote Postgres access**: `listen_addresses='*'`, `pg_hba.conf` for
   the LAN subnet
6. **Deploy health receiver** with safeguards:
   - Code: `health_receiver/app.py`
   - Service: `health_receiver/health-receiver.service` (MemoryMax=300M)
   - Requirements: fastapi, uvicorn, psycopg2-binary, python-multipart
7. **Install AdGuard Home** (install only, don't route traffic)
8. **Re-send health data** from the phone (sleep + daily metrics only, NOT
   per-minute heart rate)

### Safeguards already coded in `app.py` (not yet deployed)
- 50 MB max request body
- 5,000 records max per non-sleep metric
- 10,000 records max for sleep segments
- Batch inserts (1000 rows/transaction)
- systemd MemoryMax=300M (kills service, not the host)

### Health metrics to collect (daily only)
- resting_heart_rate, heart_rate_variability, blood_oxygen_saturation
- breathing_disturbances, apple_sleeping_wrist_temperature, respiratory_rate
- sleep_analysis (granular per-interval format)
- **Skip**: heart_rate (daily avg is noise, per-minute crashed the host)

## Key files
- `appdaemon/sleep_controller_v3.py` — controller (deployed to the HA host)
- `appdaemon/apps.yaml` — AppDaemon config (room_temp_entity, postgres_host)
- `tests/test_controller_v3.py` — 42 tests
- `health_receiver/app.py` — FastAPI receiver with safeguards
- `health_receiver/requirements.txt` — Python deps
- `health_receiver/health-receiver.service` — systemd unit with memory cap
- `config/sleep_schema.sql` — Postgres schema (sleep_segments, nightly_summary,
  health_metrics, controller_readings)

## Architecture
```
Phone (Health Auto Export) --POST JSON--> host:8080 (health receiver) --> Postgres (sleepdata)
Topper <--> Home Assistant (custom_component)
       <--> AppDaemon (sleep_controller_v3) --> InfluxDB (HA host)
                                            --> PostgreSQL (<db-host>)
Zigbee room sensors --> ZHA --> sensor entities (room temp)
```

## Lessons learned
- SD cards corrupt easily on hard power loss — always add swap, cap memory
- Per-minute health data = 100K+ records, will OOM a ~1 GB host — cap at
  5K/metric
- systemd MemoryMax prevents a service from taking down the whole host
- First boot on a large card is very slow (partition resize)
- Health Auto Export: use DAILY aggregation for metrics, granular only for sleep
- The topper's "ambient" sensor reads mattress surface heat, not room air — off
  by 10 F+
- Setting thrashing destroys sleep quality — always use deadband + cooldown
- Integer rounding in EMA learning creates convergence traps — use floats
  internally
- `_load_state` must actually USE the loaded data (it was silently discarding it
  for weeks)
- The HA recorder purges history after ~10 days by default — PostgreSQL is the
  long-term store
