# ServiceBus: DB-to-DB sync over Azure Service Bus, with a live monitor

Databases on several machines (MySQL, PostgreSQL, SQL Server) keep business tables in sync through Azure Service Bus
(run locally as emulators). Each database has a registry-driven outbox/inbox: triggers write changes to `sync_outbox`,
a per-database service publishes them to a bus topic, and the receiving database's service applies them from
`sync_inbox`. No database ever queries another directly.

A monitor sits beside it, read-only against the databases and buses: a Python **relay** polls every database and bus
and publishes health, pipelines, pairs and alerts over WebSocket/HTTP, and an Expo **dashboard** draws the estate as a
live topology graph. The relay also runs a central **scheduler**: schedules defined in the dashboard trigger scripts
deployed on the machines.

## Layout

```
README.md           this file
TaskList.md         upcoming tasks, in execution order
config_maker/       generator for the bus emulator files and one deploy package per machine, plus the platform
                    services (mysql/, postgresql/, mssql/), machine_host.py, the scheduler endpoint (common/),
                    all database SQL (sql/<platform>/) and monitor.env tooling
relay/              Python monitoring relay (FastAPI + uvicorn, port 8085), pytest suite under relay/tests/
dashboard/          Expo / React Native Web monitoring UI (web, Android, iOS)
gateway/            App Service front end (Python 3.14): serves the dashboard build, proxies /api and /ws to the relay; supervisor.py is the startup command
docs/               Obsidian vault: architecture, config reference, runbook, operations. Start at docs/index.md
```

Each of `config_maker/`, `relay/` and `dashboard/` has its own `README.md`.

## How it fits together

- **Machines**: one package folder, one process, one OS service (`SB-<id>-<name>`) per machine
  (`config_maker/deploy/<id>_<name>/`). It runs every database node of the machine and, when `machine_scheduler` is
  on, the scheduler endpoint (port 8095).
- **Services** (`config_maker/<platform>/<platform>_service.py`): one node per database (`server_id`). A sender
  thread publishes Pending outbox rows to the service's buses, receiver threads read the service's own subscription
  (`to-<id>-<name>`, filter `targetSystem = '<server_id>'`), and a heartbeat thread stamps
  `sync_pipeline.last_ping_at`.
- **Buses**: Service Bus emulators in Docker, one per bus id (bus 1: topic `sync`, AMQP 5672, health 5300; bus 2:
  topic `sync-2`, AMQP 5673, health 5301 in the lab config).
- **config_maker**: one input file (a plain relay config) generates every emulator file and, with `--package`, every
  machine package, so subscription filters and service subscription names cannot drift apart. `--check` validates it
  against the relay config.
- **Relay**: reads `relay/config/relay_config.json`, probes machines (ICMP first, TCP fallback), polls each database
  through the read-only `sb_monitor` login, checks each bus, and serves `/ws`, `/ws/machine/{id}` and a small HTTP API.
  It never writes to a database or a bus, and it does not serve the dashboard's web build. Its scheduler keeps the
  clock (UTC) and calls each machine's scheduler endpoint (time-bracket key + relay IP allowlist); every schedule
  change and test run needs the user's own account secret.
- **Dashboard**: tabs Overview, Pipelines, Alerts, Scheduler, Downtime, Notifications, with the issues sidebar on every screen. One socket for
  the machine inventory, one per online machine. Machines are labelled
  `Name (machine_label_id)`, with the id exactly as configured (e.g. `Tabish-pc (0004)`). Each pipeline is one
  logical lane made of halves: the sender half comes from the outgoing `sync_pipeline` row, the receiver half from
  the incoming row, and the middle stays blank until a bus carries that route. Lane colour comes from the heartbeat
  (`last_ping_at`); a pipeline that has never pinged is not shown as online.

Details: [docs/system-overview.md](docs/system-overview.md).

## Quick start

Windows, Python 3.9+, Node (for the dashboard), Docker (for the bus emulators).

1. **Config**. Copy `config_maker/relay_config.example.json` to `config_maker/relay_config.json` (generator input, local only) and write `relay/config/relay_config.json` (relay config; structure in `relay/README.md`). `relay/config/relay_config.example.json` is only the relay's blank fallback config (local machine, push off): the relay runs on it while `relay_config.json` is missing and switches by itself when that file is dropped in.

   The two JSON templates are mirrored and pass `make_config.py --check`: same buses, full `scheduler` section and five
   example machines (two-node Windows with a full `machine_scheduler` object, MSSQL, Linux, scheduler-only,
   monitoring-only). Replace them with your machines, keeping both files in step.
   - `dashboard/.env.example` to `dashboard/.env` (client ids/secrets must match the relay's `settings.auth`)
2. **Check, then generate bus files and machine packages**:
   ```
   python config_maker/make_config.py --check
   python config_maker/make_config.py --package
   ```
   `--check` validates the input and that both config files agree on the machines. `--package` writes
   `config_maker/buses/` and one `config_maker/deploy/<id>_<name>/` per machine. It first uninstalls services
   registered from those folders and wipes them (including `services/` scripts and `logs/`), so run it elevated when a
   package service is installed and back up scripts first. Exit 2 = problems listed, nothing written.
3. **Set up each database** from `config_maker/sql/<platform>/` (`mysql`, `postgresql`, `mssql`): `setup.sql`,
   `shared.sql`, `entities/customers.sql`, `triggers/customer.sql`, `monitor_user.sql` (password from
   `python config_maker/gen_monitor_env.py`), then seed the registry with `seed/sender.example.sql` (sender) or `seed/receiver.example.sql` (receiver).
   MySQL needs `SET GLOBAL event_scheduler = ON`. Full steps: `config_maker/README.md` ("Set up a new machine").
4. **Start the buses** (on the bus host): `config_maker\buses\emulator_1.start.cmd` and `emulator_2.start.cmd`. Poll
   `http://localhost:5300/health` and `:5301/health` until healthy; a cold start can take minutes.
5. **Deploy each machine**: copy its one `deploy\<id>_<name>\` folder (it holds the DB password; transfer it
   securely), open TCP 8095 to the relay only, and run `install_service.cmd` as Administrator (Linux:
   `sudo ./install_service.sh`). `start.cmd` runs it in a console instead. Step by step, including prerequisites,
   updating and uninstalling: [docs/runbook.md](docs/runbook.md#deploy-a-machine).
6. **Start the relay**:
   ```
   cd relay
   pip install -r requirements.txt
   python run.py
   curl http://127.0.0.1:8085/health
   ```
   `python run.py --no-log` logs only to `relay/logs/<date>_info_log.log` / `_error_log.log` and shows one status
   line. `RELAY_CONFIG=<path>` overrides the config file; bind address and port come from
   `settings.bind_host` / `settings.port`. Ctrl+C stops it in about 1.5 s. Do not run test suites in the console that
   hosts the live relay (on Windows a pid check there can send Ctrl+C to the relay).
   `requirements.txt` now includes `croniter` (scheduler). The relay is read-only against the databases and buses
   and can start at any point; schedules fire only while it runs.
7. **Start the dashboard**:
   ```
   cd dashboard
   yarn install
   yarn web             # or: yarn android / yarn ios
   ```
   Set `EXPO_PUBLIC_RELAY_WS_URL` to `ws://<relay-host>:8085/ws`. For a wall display, export with
   `npx expo export --platform web --output-dir dist --clear` and serve `dist/` from a separate static host; the
   relay must allow that page origin (`settings.ws_allowed_origins`, unless it is loopback or a private LAN address).

Stop order, readiness checks, cold-start recovery and what needs a restart: [docs/runbook.md](docs/runbook.md).

## Secrets & config (not in git)

These files hold credentials and are git-ignored (see `.gitignore`), so a fresh clone must create them locally. Only
the `*.example.json`, `monitor.env.example` and `.env.example` templates are meant to be committed.

| File | How to get it |
| --- | --- |
| `relay/config/relay_config.json` | Write it from the structure in `relay/README.md` (or copy `config_maker/relay_config.example.json` plus `settings`): DB users/passwords, alert recipients. Without it the relay runs on its blank fallback (`relay/config/relay_config.example.json`) and switches when the file appears. Every other `*.json` in `relay/config/` is ignored too. |
| `config_maker/relay_config.json` | Copy `config_maker/relay_config.example.json` and fill in the relay values plus the native bus fields (`host`, `sas_key_name`, `sas_key`, `mssql_sa_password`) and optional `node_config.service_*` overrides. |
| `config_maker/buses/`, `config_maker/deploy/` | Generated by `python config_maker/make_config.py [--package]`. Contain DB, SAS and SA credentials. `buses/emulator_<id>.env` carries the emulator variables; each `deploy/<id>_<name>/machine.json` one machine's DB and bus credentials. |
| `config_maker/monitor.env` | Generated by `python config_maker/gen_monitor_env.py` (`--regenerate` rotates it); format in `config_maker/monitor.env.example`. |
| `dashboard/.env`, `dashboard/.env.local` | Copy `dashboard/.env.example` and fill in the relay URL, client id/secret pairs and access codes. |
| `GoogleService-Info.plist`, `google-services*.json` | Firebase client configs, from the Firebase console. |
| `config_maker/sql/` | The whole folder is currently ignored by `.gitignore` (including the `seed/*.example.sql` files), so it must be copied from an existing checkout. |

`relay/state/relay_state.db` (SQLite; on the live server `/home/tj-network-monitor/config/relay_state.db`) holds the only copy of the schedules, plus accounts, sessions and push state: back it up with `python relay/state_db.py backup <file>`, never by copying the live file. Dashboard accounts are managed with `python relay/state_db.py account list|add|set-severity|set-secret|remove` (no `sqlite3` tool needed). Existing `relay/state/**/*.json` files are imported once on first start and left in place.

Also ignored: any `.env` / `*.env`, logs (`**/logs/*`), `relay/state/*`, `relay/ws_*capture*.json`, venvs,
`node_modules/`, `dashboard/dist/`, caches and editor history (`.history/`). Never paste real values into docs.

## Configuration

- Relay: one file, `relay/config/relay_config.json` (schema `relay/src/_contract/schema.py`). Top-level keys
  `settings`, `scheduler` (optional, all defaults), `alerts`, `service_busses`, `services`, `machines`
  (`machines[].machine_scheduler` turns the scheduler on per machine). Re-read on change; `bind_host`/`port` need a
  restart.
  Reference: [docs/relay/config-reference.md](docs/relay/config-reference.md).
- Services and buses: generated only, never hand-edited. Change the generator input and re-run
  `make_config.py --package`, then reinstall the machine; a subscription/filter change also needs
  `emulator_<id>.recreate.cmd` (drops in-flight messages).
- Scheduler: [docs/scheduler/config.md](docs/scheduler/config.md) (every key, per-machine overrides, interpreters).
- `server_id` is unique across all database nodes (lab convention `<machine number>001`); the config is the source
  of truth.
- Every port, file and env var in one place: [docs/config-reference.md](docs/config-reference.md).

## Testing

```
cd relay && pytest                    # relay suite; no infrastructure needed for most tests
python -m pytest config_maker/tests   # generator, package and scheduler endpoint tests
cd dashboard && yarn typecheck     # dashboard type check
```

Live-lab tests (real databases and buses), from `cmd.exe`:

```
set RELAY_LIVE_LAB=1
cd relay
pytest
```

The value must be exactly `1` (PowerShell: `$env:RELAY_LIVE_LAB = "1"`).

- Live-lab tests seed and delete rows in real databases and buses. They are disabled unless `RELAY_LIVE_LAB=1`, and read
  connection details from `config_maker/configs/*_<platform>-local.json`, which `make_config.py` no longer generates.
- Only one relay pytest run at a time: a session fixture holds `relay/.pytest-db.lock`.
- Tests marked `elevated` stop a real Windows service and skip unless run as Administrator.
- The dashboard can run with no relay: `EXPO_PUBLIC_FIXTURE=1` renders bundled fixture data.
- Guided full-system test with fault injection: [docs/testing.md](docs/testing.md).

## Running tests locally

The GitHub Actions workflows no longer run tests; run them on your machine. Needs Python 3.12 or newer (3.14 used for the check) and Node >=24.12 with yarn. In PowerShell, from the repo root (venvs outside the repo are fine; any folder works):

```
# relay (about 4 minutes; one run at a time)
py -3.14 -m venv $env:TEMP\relay-venv
& $env:TEMP\relay-venv\Scripts\python -m pip install -r relay\requirements.txt
cd relay; & $env:TEMP\relay-venv\Scripts\python -m pytest -q -p no:cacheprovider; cd ..

# config_maker (same venv as relay)
& $env:TEMP\relay-venv\Scripts\python -m pytest config_maker\tests -q -p no:cacheprovider

# gateway
py -3.14 -m venv $env:TEMP\gateway-venv
& $env:TEMP\gateway-venv\Scripts\python -m pip install -r gateway\requirements-dev.txt
cd gateway; & $env:TEMP\gateway-venv\Scripts\python -m pytest -q -p no:cacheprovider; cd ..

# dashboard (no unit tests: type check and Firebase config check)
cd dashboard; yarn install --frozen-lockfile; yarn typecheck; yarn check:firebase; cd ..
```

Run the relay tests from `relay\` (its `pytest.ini` sets the paths). Use `py -V:<tag>` (see `py -0`) if `py -3.14` is not found.

## Live server (Azure App Service)

One app, `devmonitoringApp` (Linux, Python 3.14), runs the gateway, the dashboard build and the relay from `/home/tj-network-monitor`:
`deployed/` (the package, replaced on every deploy), `config/` (`relay_config.json`, `relay_state.db`, `scheduler/`, `logs/`, `backups/`, `scripts/` env files, the Firebase key) and `venv-relay`, `venv-gateway`.
The Startup Command is `python3 /home/tj-network-monitor/deployed/gateway/supervisor.py`. The GitHub workflow `.github/workflows/Development_devmonitoringApp.yml` builds the package and deploys it into `deployed/` (the SCM site must allow the runner's address); never use the Portal's zip deploy page. Which console to use, manual deploy, rollback, network routes the app needs, push setup and the failure list: [docs/operations.md](docs/operations.md#live-server-azure-app-service) and [docs/relay/push-setup.md](docs/relay/push-setup.md).

## Documentation

Obsidian vault in `docs/` (rewritten from the code on 2026-12-09 after the original was lost). Start at [docs/index.md](docs/index.md). Per-file reference mirroring the source tree: [docs/architecture/README.md](docs/architecture/README.md).

| Doc | What it covers |
| --- | --- |
| [docs/index.md](docs/index.md) | Vault home: links every doc |
| [docs/system-overview.md](docs/system-overview.md) | How services, buses, relay, gateway and dashboard fit together |
| [docs/runbook.md](docs/runbook.md) | Setup, start/stop order, deploying a machine |
| [docs/operations.md](docs/operations.md) | Health, alerts, silences, troubleshooting, the live Azure server (layout, deploy, consoles, network routes) |
| [docs/config-reference.md](docs/config-reference.md) | Config files, ports, environment variables |
| [docs/dashboard-data-contract.md](docs/dashboard-data-contract.md) | Relay HTTP and WebSocket contracts |
| [docs/relay/_index.md](docs/relay/_index.md) | Relay, config reference, state database |
| [docs/config_maker/_index.md](docs/config_maker/_index.md) | Generator (reconstructed 2026-12-09): usage, packages, endpoint |
| [docs/scheduler/_index.md](docs/scheduler/_index.md) | Scheduler: triggers, runs, config, local scripts |
| [docs/dashboard/_index.md](docs/dashboard/_index.md), [docs/gateway/_index.md](docs/gateway/_index.md) | Dashboard and gateway |
| [docs/github-actions.md](docs/github-actions.md), [docs/testing.md](docs/testing.md) | CI/CD and tests |
| [docs/relay/push-setup.md](docs/relay/push-setup.md) | Push notifications end to end |
