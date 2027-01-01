# Devops-Glue CD — Administrator Manual

> For system administrators: requirements, configuration, deployment, and operations.

## 1. Prerequisites

### Python Dependencies

| Package | Version | Purpose |
|---------|---------|---------|
| Python | 3.10+ | Runtime |
| fastapi | 0.115+ | Web framework |
| uvicorn | 0.34+ | ASGI server |
| paramiko | 3.5+ | SSH / SFTP connectivity |
| pymysql | 1.1+ | MySQL driver |
| pydantic-settings | 2.0+ | Environment configuration |
| requests | 2.31+ | HTTP client |
| python-multipart | 0.0.9+ | File upload |

| Devops-Glue API | Devops-Glue CD |
|:---:|:---:|
| v2.11.8 | v1.6.5 |
| v2.11.7 | v1.6.4 |
| v2.11.0 | v1.6.3 |
| v2.10.0 | v1.6.0 |
| v2.9.0 | ≥v1.6.0 |
| v2.8.9 | v1.5.7 |
| v2.8.8 | v1.5.6 |
| v2.8.7 | v1.5.x |
| v2.8.6 | v1.5.x |
| v2.8.5 | v1.5.x |
| v2.8.4 | v1.5.x |
| v2.8.3 | v1.5.x |
| v2.8.2 | v1.5.x |
| v2.8.1 | v1.5.x |
| v2.8.0 | v1.5.x |
| v2.7 | v1.5 |
| v2.6 | v1.4 |
| v2.5 | v1.3 |
| v2.4 | v1.2 |

### Frontend

| Component | Description |
|-----------|-------------|
| Vue 3 + Vite | Main dashboard SPA |
| Vue Router 4 | Client-side routing (Web History mode) |
| xterm.js 5.3 | Web terminal (lazy-loaded) |

### Server-side (Optional)

| Component | Description |
|-----------|-------------|
| Docker / Podman + Compose provider | Single-host & Compose deployment targets (`docker-compose`, `docker compose`, `podman compose` or `podman-compose`) |
| Kubernetes 1.19 ~ 1.31 | K8s cluster (see K8s version policy) |
| metrics-server | Prerequisite for resource monitoring |
| Argo CD v2.9+ / Flux CD | GitOps CD (optional) |
| Helm 3+ | K8s package manager (optional) |
| Ansible | Infrastructure automation (optional) |
| MySQL 8.0+ / MariaDB 10.4+ | Database (recommended for production) |

## 2. Configuration (two files)

Configuration is split into two layers:

| File | Contents | Maintained by |
|------|----------|---------------|
| Repo-root `.env` | **Deployment config**: database, SECRET_KEY, Harbor / CI credentials, listen address, TZ, proxy hops | per environment (`cp .env.example .env`) |
| `config/app.env` | **Application parameters**: timeouts / cache TTLs / intervals / truncation / namespaces / roles | shipped with releases, sane defaults — usually no change |

Precedence: **process environment > root `.env` > `config/app.env` > code defaults**. To override an application parameter temporarily, just add it to the root `.env` (compose injects it into the container in Docker) — **no image rebuild needed**.

### 2.1 Deployment config: repo-root `.env`

```env
# ── Database (required; points to the database holding the CD tables — shared with Glue or dedicated) ──
DB_DRIVER=sqlite
DB_PATH=config/data/data.db      # bare-metal; use /data/data.db in the container (writable cd_data volume)
# mkdir -p config/data && chown 1000:1000 config/data
# MySQL mode (recommended for production):
# DB_DRIVER=mysql
# DB_HOST=127.0.0.1
# DB_PORT=3306
# DB_NAME=devops_cd
# DB_USER=root
# DB_PASS=

# ── Registry credentials (address / type come from the Glue contract, not local config) ──
# The address and type are delivered by the Glue contract endpoint
# GET /api/integration/services/cd (registry_url / registry_type, Glue ≥ 2.11); credentials are not
# part of the contract, so keep the account/password here.
REGISTRY_USER=admin
REGISTRY_PASSWORD=

# ── Glue API (required: OIDC identity / permissions / contract gate all go through the Glue API — needed for login) ──
CI_API_URL=http://127.0.0.1:8080      # Devops-Glue API base URL (with port)
CI_API_TOKEN=dg_xxx                   # API token (dg_ prefix, service account / third-party)
# CI_ADMIN_USER=admin                 # fallback admin account login (only when token empty)
# CI_ADMIN_PASS=                      # fallback admin account password (only when token empty)

# ── Encryption key (openssl rand -base64 32; encrypts SSH passwords/private keys) ──
# Required for docker compose: the container runs read-only, so the auto-generated .cd_secret_key
# cannot be written and `env-check` aborts before startup.
# Bare-metal (non-read-only) runs may leave it empty: a key is auto-generated on first run into
# .cd_secret_key (do not commit or delete).
# Public sample values devops_cd_2026 / change_me_to_secret are rejected and replaced by a random key.
SECRET_KEY=

# ── Trusted reverse-proxy hops (no consumer left; kept for old configs only) ──
TRUSTED_PROXY_HOPS=0

# ── Login method (Devops-Glue single sign-on, the only way in) ──
# The three keys below are required; miss any and the compose precheck aborts / bare-metal startup logs an ERROR
OIDC_ISSUER=http://glue.example.com        # public Glue URL; must equal the discovery issuer exactly
CD_OIDC_SECRET=                            # must match Glue oauth_clients['cd']['secret']
CD_OIDC_REDIRECT_URI=http://cd.example.com/api/auth/oidc/callback   # exact match with the value registered in Glue

# ── Listen address / timezone ──
# The container listens on 8081 by default; set PORT in root .env to change it
# HOST=0.0.0.0
# PORT=8081
# TZ=Asia/Shanghai   # passed through from root .env only when set there; compose does not inject TZ
```

### 2.2 Application parameters: `config/app.env` (shipped in the image, usually no change)

```env
OIDC_REVALIDATE_SECONDS=60  # lazy revalidation window: upper bound for demotion / disable to take effect (s)
AUTH_TOKEN_TTL_HOURS=24     # login token TTL (hours)
ALLOW_EMPTY_SYSTEMS=true    # allow users whose systems field is empty (code default: false)
SUPER_ADMIN_ROLE=super_admin
DB_POOL_MAX=10
DB_POOL_MIN=2
SSH_TIMEOUT=30
SSH_KEEPALIVE=30
SSH_AUTO_TRUST=false        # deprecated, kept for old configs only
FLUX_NAMESPACE=flux-system
K8S_HELM_TIMEOUT=300
K8S_ROLLOUT_TIMEOUT=120
ARGOCD_VERIFY_TLS=false
CI_TIMEOUT=30
MONITORING_ENABLED=true
MONITOR_CACHE_SERVERS=60
MONITOR_CACHE_SYSTEM=30
MONITOR_CACHE_NODES=30
MONITOR_CACHE_PODS=30
MONITOR_CACHE_DOCKER=30
MONITOR_CACHE_POD_DETAIL=15
ALERT_CHECK_INTERVAL=60
REGISTRY_SYNC_INTERVAL=30
LOG_TRUNCATE_CHARS=20000
NOTIFY_TRUNCATE_CHARS=200
DISPLAY_TIMEZONE=UTC        # UI display and scheduled-input conversion; empty = browser local time
LOG_DIR=/data/logs/cd-platform  # Daily-rotated app.log / access.log / error.log
LOG_RETENTION_DAYS=90       # Number of daily files to keep
LOG_TO_STDOUT=true          # Keep console output alongside log files
NOTIFY_DEFAULT_LANG=en      # Default notification language for empty or placeholder-only templates (en | zh)
```

Timestamps and `scheduled_at` are stored and compared in UTC. `DISPLAY_TIMEZONE` only controls frontend display and scheduled-input conversion: the shipped `config/app.env` sets it to `UTC`, while an empty value uses the browser's local timezone. Server-side scheduling does not read `TZ`.

File logs rotate at UTC midnight into `app.log`, `access.log` and `error.log` under `LOG_DIR` (the `cd_data` volume mounted at `/data`), keeping `LOG_RETENTION_DAYS` daily files; console output stays enabled when `LOG_TO_STDOUT=true`. If `LOG_DIR` is not writable, file logging is skipped and console output remains.

Bot notifications and alerts follow the configured template language: a template containing Chinese text produces Chinese messages, an English template produces English messages, and an empty or placeholder-only template uses `NOTIFY_DEFAULT_LANG` (`en` by default). See `USER_MANUAL.md` §5 and §7.3 for the alert and Bot template variable lists.

### 2.3 Joint Deployment (sharing Devops-Glue's Docker Compose / `.env`)

Devops-Glue's `docker-compose.yml` ships a built-in `devops-cd` section (`build: ../devops_cd`, commented out by default) — uncomment it to bring CD into the same compose project. That section reuses Glue's root `.env` via `env_file: .env`; its `environment` block only sets `PYTHONUNBUFFERED / HOST / PORT` (the `CI_API_URL / CI_API_TOKEN` lines are pre-commented placeholders) and does not override `SECRET_KEY`.

**Variables shared straight from Glue's root `.env`** (CD ignores keys irrelevant to it):

| Variable | Notes |
|----------|-------|
| `DB_DRIVER / DB_HOST / DB_PORT / DB_USER / DB_PASS` | shared as-is when one database is used; **for a dedicated CD database you must override `DB_NAME` in the CD section's `environment`** (e.g. `DB_NAME: devops_cd`) — `env_file` alone would carry Glue's database name |
| `REGISTRY_USER / REGISTRY_PASSWORD` | both services point at the same image registry; standard registry:2 also uses these credentials. The registry **address and type are not configured here** — they come from the Glue contract endpoint (Glue ≥ 2.11) |
| `SECRET_KEY` | shared via `env_file: .env`; the shipped Glue CD section neither sets nor enforces it |
| `CI_API_TOKEN` | shared: CD calls the Glue API with the same service token |
| `CD_API_TOKEN` | must be identical on both sides: CD validates the inbound Bearer, Glue presents it when pulling deploy-logs |
| `DISPLAY_TIMEZONE` | optional CD override for UI display and scheduled-input conversion; scheduling and storage remain UTC |
| `LOG_DIR / LOG_RETENTION_DAYS / LOG_TO_STDOUT` | optional CD overrides for the daily-rotated log directory, retention in days (default 90) and console output |
| `NOTIFY_DEFAULT_LANG` | optional CD override for the default notification language when the template has no literal text (`en` default, or `zh`) |

**Glue-only keys, silently ignored by CD**: `DB_ROOT_PASS / CD_BASE_URL / TRUSTED_PROXY_HOPS`.

**CD-specific required keys** (add them to Glue's root `.env`; `env_file` injects them into the CD container): `OIDC_ISSUER / CD_OIDC_SECRET / CD_OIDC_REDIRECT_URI`.

### 2.4 Bare-Metal Deployment: Required Config

Copy `.env.example` to `.env` and fill it in per the table below (startup steps: see the README quick start — `python -m venv venv` → install deps → `python main.py`):

| Section | Variables | Required? |
|---------|-----------|-----------|
| Database | `DB_DRIVER=sqlite` + `DB_PATH` (or the 5 MySQL keys) | required |
| OIDC SSO | `OIDC_ISSUER / CD_OIDC_SECRET / CD_OIDC_REDIRECT_URI` | required (missing one → ERROR at startup, login page lists what is missing) |
| Glue API | `CI_API_URL / CI_API_TOKEN` | required (needed for login) |
| Registry credentials | `REGISTRY_USER / REGISTRY_PASSWORD` | optional for private-registry login; when absent, CD skips login and logs a warning (the registry address and type come from the Glue contract endpoint, not from local config) |
| Plain-HTTP registry | `REGISTRY_INSECURE_AUTO` | optional (default `false`: only check that the target engine allows the contract's `http://` registry — Docker `insecure-registries` or Podman `registries.conf` — then abort with copy-pasteable fix commands and no Docker Hub fallback; `true`: CD appends the entry to the target's `/etc/docker/daemon.json` (Docker) or `~/.config/containers/registries.conf` (Podman) after a backup, then reloads/restarts docker when needed) |
| Encryption key | `SECRET_KEY` | may stay empty: auto-generated into `.cd_secret_key` on first run (do not commit or delete) |
| Optional | `TZ / HOST / PORT / DINGTALK_SECRET / CD_API_TOKEN` (required once deploy-logs pulling is enabled) | as needed; `PORT` changes the listening port and defaults to 8081, and `TZ` is only passed through when set in root `.env` |

### 2.5 Container Engines (Docker / Podman)

Server types are `ssh`, `docker`, `podman` and `k8s`. New servers have **no default type**: select one explicitly or use **Detect Container Type** on the server form. Detection probes the host over SSH; a single available engine is filled in automatically, while a host with both Docker and Podman leaves the choice to the user. Both Docker and Podman servers are listed on the Compose deployment page (`deploy_type=compose`).

| Engine | CLI | Compose provider used on the target |
|--------|-----|-------------------------------------|
| docker | `docker` | `docker-compose` (v1) if installed, otherwise `docker compose` (v2) |
| podman | `podman` | `podman compose` wrapper if available, otherwise `podman-compose` |

**Plain-HTTP private registries**: when the Glue contract delivers a `http://` registry URL, check the target engine's configuration before deploying.

- Docker: add the registry to `insecure-registries` in `/etc/docker/daemon.json` (or `daemon.json.d/*.json`), then reload or restart docker.
- Podman: add an entry to `/etc/containers/registries.conf` (system-wide) or `~/.config/containers/registries.conf` (the SSH user, also used by rootless):
  ```toml
  [[registry]]
  prefix = "reg.example.com:5000"
  location = "reg.example.com:5000"
  insecure = true
  ```
  CD reads these files and, with `REGISTRY_INSECURE_AUTO=true`, backs up and appends the block to the user-level file; no daemon restart is needed. Podman login and manifest inspection also pass `--tls-verify=false` for such registries.

**Credentials / authfile**: Podman login writes to `$HOME/.config/containers/auth.json` via `--authfile`, and Compose pulls run with `REGISTRY_AUTH_FILE` pointing at the same file, so the SSH user must be able to write there. Docker uses the daemon's existing credential store.

**Rootless Podman**: CD runs every command as the configured SSH user, so that user's `registries.conf` and `auth.json` apply; it must be able to run `podman info`, `podman compose` (or `podman-compose`), and write to its own `~/.config/containers` directory. Rootless containers cannot bind privileged host ports by default — use an unprivileged published port or adjust `net.ipv4.ip_unprivileged_port_start` on the host.

## 3. Database

> **Critical**: CD only reads and writes its own `cd_*` tables — they may share one database with Devops-Glue or live in a dedicated CD database (e.g. `devops_cd`). CD never reads any CI table; cross-service data (enablement state, identity, permissions, builds/tags) travels over Glue's HTTP API. The only channel for the enablement state is the contract endpoint `GET /api/integration/services/cd`; when it cannot be reached, CD fails closed as "contract unreachable" (503 `errors.ci_contract_unreachable`) — see "How the contract is read" below.

| Driver | Use Case | Notes |
|--------|----------|-------|
| `sqlite` | Dev / single instance | When sharing one database, point to the same `.db` file; mount a shared volume for containers |
| `mysql` | Production (recommended) | Avoids SQLite write contention |

### Who Creates the CD Tables (Integrated-Service Switch = Deployment Gate)

Whether "CD is enabled" is decided by the switch in the Devops-Glue console ("API Integration Services"): CD reads the row's two switches — `enabled` and `provision` — through Glue's contract endpoint `GET /api/integration/services/cd` instead of guessing from "does the table exist".

| Contract reply | What CD does | When it is not satisfied |
|--------------------|--------------|--------------------------|
| not enabled (`enabled<>1`) | **zero DDL**: no table, no column, no index | login and every request carrying a session get 503 `errors.cd_not_enabled` (points you to the CI console) |
| `enabled=1` + `provision='auto'` | **CD creates its tables automatically** (MySQL and SQLite alike): on first connect it creates every table in `CD_REQUIRED_TABLES` (14 today) + adds missing columns + indexes | incomplete tables (creation failed, someone DROPped one, …) → 503 `errors.cd_not_deployed` (restart CD to self-heal) |
| `enabled=1` + `provision='manual'` | **zero DDL**: only pre-created tables are accepted (MySQL: an administrator imports `database/init_mysql.sql`) | any table missing → 503 `errors.cd_not_deployed` (import the DDL script) |

Key points:

- **Enabling happens only in the CI console** (Devops-Glue → "API Integration Services → Enable" → turn on Devops-CD): CD offers no self-service entry and **never lets you in just because the tables happen to exist**;
- **How the contract is read**: the only channel is Glue's contract endpoint `GET /api/integration/services/cd` (the existing service token's `build.read` scope is enough). When it cannot be reached (older Glue → 404/405, network/auth failure, `CI_API_URL` unset, response missing the `enabled` field), CD fails closed as "contract unreachable" (503 `errors.ci_contract_unreachable`) — never treated as "not enabled". The channel is cached for a window (`CI_CONTRACT_TTL`, 30s by default, `0` = ask every request), so a switch flipped in the console takes effect within one window;
- `provision` is written by CI at the moment of enabling, following its own migration mode (`DB_AUTO_MIGRATE` on → `auto`, off → `manual`); CD only reads it;
- **Disabling only freezes admission**: nothing is `DROP`ped or wiped; after re-enabling, historical data is still there;
- the gate covers login, every request carrying a session, the public webhook receiver and the WebShell handshake. On OIDC start/callback, browser navigations are redirected with 302 to `/login?error=...`, while XHR/script requests receive the corresponding 503; `/health`, `/api/info` and `/metrics` stay available for troubleshooting.

**`provision='manual'` (MySQL)**: an administrator imports the DDL script by hand — that script is also how the schema is upgraded, and it must create **every table of the `CD_REQUIRED_TABLES` inventory** (14 today; when tables are added or removed that list is the one source of truth and the gate, error messages and warnings follow automatically — no hard-coded counts):

```bash
mysql -u root -p <target_db> < database/init_mysql.sql
```

The target database is where the CD tables live (Glue's database when sharing one, or a dedicated CD database such as `devops_cd` when split). The script is idempotent (`CREATE TABLE IF NOT EXISTS` plus `INFORMATION_SCHEMA`-guarded helpers), safe to re-run; **re-run it after every upgrade**. With the current inventory (14 tables) the database then contains the CD tables below:

| Table | Description |
|-------|-------------|
| `cd_servers` | Deployment target servers |
| `cd_deploy_logs` | Deployment records (incl. rollback parameter snapshots, `heartbeat_at` for interrupted-deploy recovery) |
| `cd_bots` | Notification bots |
| `cd_registry_repositories` | Harbor repository metadata |
| `cd_registry_artifacts` | Artifact/tag information |
| `cd_custom_monitors` | Custom monitor definitions |
| `cd_custom_monitor_metrics` | Monitor metric definitions |
| `cd_alert_rules` | Alert rules |
| `cd_config` | System configuration key-value pairs |
| `cd_webhooks` | Webhook receiver config (token + linked Bot) |
| `cd_webhook_events` | Incoming webhook event log (raw payload) |
| `cd_sessions` | Opaque session tokens (SHA-256 digests; logout deletes the row for immediate revocation) |
| `cd_approvals` | Deployment approval tickets (status machine: pending → approved → deploying → deployed/failed, plus rejected/cancelled; `scheduled_at` for scheduled publish) |
| `cd_approval_rules` | Per-project approval rules (approver users / roles) |

CI reads deployment records over HTTP rather than a shared view: `GET /api/integration/deploy-logs` (inbound static token `CD_API_TOKEN`, `Authorization: Bearer`, constant-time comparison) returns the 10 audit columns with `project` (LIKE) / `status` / `deploy_type` (exact) / `date_from` / `date_to` (inclusive, `YYYY-MM-DD`) filters and `page` / `per_page` (≤100) pagination. Without a date filter it returns the last 30 days; availability is carried by status codes (200 available, 401 token, 503+error_key CD unavailable). The shared `v_glue_deploy_logs` view is removed.

**Structural parity with `provision='auto'`**: in auto mode CD creates its MySQL tables from the DDL embedded in the code (`backend/database.py::_MYSQL_TABLE_DDL`, with the index and missing-column migration lists right next to it). Its **table set, per-table column set and index list** are locked item by item against `database/init_mysql.sql` by `backend/tests/test_cd_schema_sources.py` — both modes (auto-create vs. manual import) must yield the same schema, so one database never ends up with two structures.

**Gate behaviour in SQLite mode** (dev / single instance): with `provision='auto'` the CD tables are created together with the DB file, so the gate is normally open and development stays frictionless. If someone manually `DROP TABLE`s one at runtime (e.g. to reproduce an issue), the gate immediately answers 503 for login and every operation (it only reports — it never silently repairs), and **restarting the service re-creates the tables and heals it**. If the CI side runs in `manual` mode (`DB_AUTO_MIGRATE=false`) while CD uses SQLite, CD also performs **zero DDL** and the hint tells you to have an operator create the tables or to switch CI back to auto-migrate and re-enable — the message always follows `provision` and never points you at the wrong fix.

**Another 503: contract unreachable (distinct from the above)** — when the contract endpoint cannot be asked (`CI_API_URL` / CI API token unset, older Glue → 404/405, network/auth failure, response without `enabled`), login and the endpoints return 503 `errors.ci_contract_unreachable` (`error_params` carries `reason`). That means **check Glue / `CI_API_URL` / the CI API token** — it is neither "not enabled" nor "the database is broken".

**The other 503: database unavailable (distinct from the above)** — when the SQLite file is read-only / the disk is full / the file is locked, when the DB file cannot be opened, or when MySQL hands out no connection, login and the endpoints return 503 `errors.db_unavailable` (`error_params` carries the driver and the underlying cause). That is an **environment** problem: check connectivity/configuration, the data directory's write permission and free disk space — do **not** re-run the DDL script (it cannot fix it and you would be looking in the wrong place). In SQLite mode make sure the data directory is writable and the disk is not full.

## 4. Deployment

### Direct Run

```bash
cd devops_cd
python -m venv venv
source venv/bin/activate  # Linux/macOS
# venv\Scripts\activate   # Windows

pip install -r requirements.txt
cp .env.example .env
# Edit .env for the database and the registry credentials

python main.py
# Open http://localhost:8081
```

### Docker Compose

```bash
cp .env.example .env
# Edit .env for the database and the registry credentials

docker compose up -d
# Or: Podman 4.7.0+ with Docker Compose v2.2.0+ as the external provider
podman compose up -d
# Open http://localhost:8081
```

> **Podman version and provider**: `podman compose` requires **[Podman 4.7.0+](https://podman-desktop.io/docs/compose/running-compose)** and an external Compose provider. For the CD service container, use **Docker Compose v2.2.0+** as the provider and verify with `podman --version` and `podman compose version`; this baseline supports the `service_healthy` and `service_completed_successfully` startup gates.
>
> **Stable `podman-compose` v1.6.0 is not supported for this CD startup path**: it maps `service_completed_successfully` to `stopped`, so a failed `env-check` is not guaranteed to block CD startup. The [exit-code fix](https://github.com/containers/podman-compose/commit/19bd95e9a1f220fafeb873e489691c75942e9e89) is currently only on the development branch; no released `podman-compose` minimum is declared for this fail-closed path. This restriction applies to running the CD service itself, not to CD deploying an application's own Compose file to a Podman target.

> **SQLite note**: The shipped `docker-compose.yml` mounts a writable `cd_data:/data` volume; set `DB_DRIVER=sqlite` and `DB_PATH=/data/data.db` in the root `.env`. When sharing one `.db` file with the PHP API, replace the named volume with a bind mount to the same host directory (e.g. `config/data:/data:rw`) so both containers access the same file; the container root filesystem is read-only.

#### Deploying with Devops-Glue

CD Service's `cd_*` tables may share Devops-Glue's database (`devops_glue`) or live in a dedicated CD database (e.g. `devops_cd`). Three deployment strategies depending on host layout:

**Option A: Same-host Combined Deploy**

Add the cd-service block into Devops-Glue's `docker-compose.yml`. Docker DNS works automatically within the same compose file:

```yaml
# Append to Devops-Glue's docker-compose.yml:
  cd-service:
    build:
      context: ../devops_cd
      dockerfile: Dockerfile
    container_name: cd-service
    env_file:
      - ../devops_cd/.env
    environment:
      PYTHONUNBUFFERED: "1"
      HOST: 0.0.0.0
      PORT: ${PORT:-8081}
    ports:
      - "${PORT:-8081}:${PORT:-8081}"
    restart: unless-stopped
    depends_on:
      mysql:
        condition: service_healthy
```

Set `DB_HOST=devops-mysql` (the MySQL container name in CI) in `.env`.

**Option B: Same-host Separate Deploy**

Two independent compose files on the same machine, connected via an external Docker network:

```bash
# 1. Create a shared network
docker network create devops-net
```

Both compose files join this network:

```yaml
# CD Service docker-compose.yml
networks:
  devops-net:
    external: true
```

```yaml
# Devops-Glue docker-compose.yml — append:
services:
  mysql:
    networks:
      - devops-net
  devops-glue:
    networks:
      - devops-net

networks:
  devops-net:
    external: true
```

Set `DB_HOST=devops-mysql` in the CD Service `.env`. Docker's built-in DNS resolves container names across the shared network. MySQL does not need to expose ports to the host.

**Option C: Cross-host Deploy**

CD Service and MySQL run on different machines. Container-name DNS no longer works — MySQL must expose its port and CD Service connects via the host IP.

Expose MySQL port in the CI compose file:

```yaml
# Devops-Glue docker-compose.yml
services:
  mysql:
    ports:
      - "3306:3306"   # Expose MySQL to host network
```

Ensure MySQL allows remote connections (default in the container), and open port 3306 in your firewall/security group.

CD Service `.env`:

```env
DB_DRIVER=mysql
DB_HOST=192.168.x.x    # IP of the MySQL host machine
DB_PORT=3306
DB_NAME=devops_glue
DB_USER=root
DB_PASS=your_password
```

> **Note**: In cross-host mode, the CD Service compose file can omit `networks` entirely (or use the default bridge) — `devops-net` is not needed.

### Frontend Build

```bash
cd frontend
npm install
npm run build    # Output to ../static/
```

## 5. Kubernetes Version Compatibility

This project interacts with K8s clusters via **SSH + kubectl CLI** (no Kubernetes Python API client). Compatibility depends on the installed kubectl version and the APIs supported by the target cluster.

| Feature | Min Version | Notes |
|------|:---:|------|
| Resource monitoring (kubectl top) | 1.8 | Requires **metrics-server** |
| Pod/Node info display | 1.2 | kubectl get -o custom-columns |
| kubectl apply / rollout | 1.2 | Basic deployment operations |
| Helm deployment | 3.0+ | Helm CLI, decoupled from K8s version |
| Argo CD deployment | 2.9+ | REST API, decoupled from K8s version |
| Flux CD deployment | 0.x / 2.x | kubectl patch, decoupled from K8s version |

No per-minor K8s acceptance matrix is included here. Before deployment, verify the commands used by the selected mode against the target cluster; early JSONPath fields and cluster APIs may differ.

> K8s 1.24+ removed dockershim. Clusters using containerd/CRI-O: `docker stats` unavailable (does NOT affect `kubectl top pods`).

### K8s Deployment Modes

Devops-Glue CD supports four K8s deployment modes, each with different working principles and CD roles:

#### kubectl Mode (Direct Deployment)

**Principle**: CD connects to K8s nodes/jump hosts via SSH, directly operates the cluster using `kubectl apply` + `rollout restart`.

**What CD does**:
1. SSH connection to target server (K8s node or bastion with kubectl configured)
2. Reads remote YAML file (or downloads URL YAML), replaces `{IMAGE}:{TAG}` with actual image
3. `kubectl apply -f` uploads and applies YAML to cluster
4. `kubectl rollout restart deployment/<name>` triggers rolling restart
5. `kubectl rollout status` waits for deployment to complete (default 120s timeout)
6. Verifies old/new Pod changes, determines deployment success/failure

**Use Cases**: Traditional kubectl operations without GitOps tools. Teams accustomed to directly applying YAML.

**Prerequisites**:
- kubeconfig configured on target server (~/.kube/config)
- kubectl version on server compatible with cluster
- YAML template contains `{IMAGE}:{TAG}` placeholder

#### Argo CD Mode

**Principle**: CD remotely updates Application parameters via Argo CD REST API, then triggers Sync. Argo CD handles the actual GitOps deployment.

**What CD does**:
1. Calls Argo CD API `GET /api/v1/applications/<name>` to find Application (or searches all Apps by image name if not found)
2. Selects update strategy based on Application type:
   - **Helm**: patches `spec.source.helm.parameters` with `image.tag`
   - **Kustomize**: patches `spec.source.kustomize.images` with `newTag`
3. Calls API `PUT /api/v1/applications/<name>` to submit update
4. Calls API `POST /api/v1/applications/<name>/sync` to trigger Argo CD sync
5. Polls Application status (`/api/v1/applications/<name>`), waits for Health = "Healthy" (max 60s)
6. Determines deployment success/failure based on Health/Sync status

**Use Cases**: Teams using Argo CD for GitOps. CD acts as a "trigger" for Argo CD, not directly operating the cluster.

**Prerequisites**:
- Argo CD deployed and accessible via HTTPS
- CD can obtain Argo CD API Token (passed via server's password field)
- Application already exists with Helm/Kustomize image parameters configured

**What CD does NOT do**:
- Does not directly operate kubectl
- Does not create/modify Argo CD Applications
- Does not manage Git repositories or Helm Charts

#### Flux CD Mode

**Principle**: CD directly patches Flux CD's HelmRelease/Kustomization resources via SSH + kubectl, triggers Flux reconcile, and Flux handles the actual deployment.

**What CD does**:
1. SSH connection to K8s node
2. Looks up the HelmRelease/Kustomization by the explicit resource name and kind from the deployment form; it does not scan the namespace for an image-name match
3. Uses `kubectl patch` to update image tag:
   - **HelmRelease**: patches `spec.values.image.tag`
   - **Kustomization**: patches `spec.images[].newTag`
4. Uses `kubectl annotate` to set `reconcile.fluxcd.io/requestedAt`, requesting Flux reconciliation
5. Polls for Flux reaction (max 90s):
   - Detects new Pod appearing or old Pod terminating
   - Checks if Flux resource's Ready condition shows errors
6. Finds corresponding Deployment name, executes `kubectl rollout status` to wait for rollout completion
7. Determines success/failure based on rollout status result

**Use Cases**: Teams using Flux CD for GitOps. CD acts as a "trigger" for Flux, enabling rapid iteration via kubectl patch + annotate.

**Prerequisites**:
- Flux CD deployed in `flux-system` namespace
- Cluster accessible via SSH + kubectl
- HelmRelease/Kustomization resources already exist with correct images referenced

**What CD does NOT do**:
- Does not directly create Pods/Deployments
- Does not manage Git repositories
- Does not install/configure Flux CD

#### Mode Comparison

| Aspect | kubectl | Argo CD | Flux CD |
|--------|---------|---------|---------|
| Cluster Interaction | SSH + kubectl CLI | REST API (HTTPS) | SSH + kubectl CLI |
| Deployment Executor | CD directly executes kubectl | Argo CD executes | Flux CD executes |
| Image Update | Render YAML → apply | API patch Application params | kubectl patch HelmRelease/Kustomization |
| Trigger Method | Direct apply | API call sync | annotate triggers reconcile |
| Completion Check | `kubectl rollout status` | Argo CD Health/Sync polling | Flux Ready checks and rollout status |
| Network Required | SSH access to K8s node | HTTPS access to Argo CD | SSH access to K8s node |
| Additional Components | None | Argo CD + Token | Flux CD + kubectl |
| Suitable Teams | Traditional kubectl ops | Argo CD GitOps | Flux CD GitOps |

## 6. Approval & Rollback

### Approval Rules (审批)

Deployments can be gated by an approval workflow. Rules are stored in `cd_approval_rules` and managed in the **Approvals** view (requires the `cd.deploy.approve` permission):

- **Project scope**: a rule applies to a specific project (comma-separated list) or `*` as the global default.
- **Enabled**: master switch.
- **Target environments** (`require_envs`): comma-separated environment tags; a deployment requires approval only when its target servers carry at least one matching tag. Leave empty to require approval for all environments.
- **Approver role** (`approver_role`, default empty = explicit approvers only) and/or **explicit approvers** (`approvers`, comma-separated usernames — takes precedence over the role). On save, role and user references are validated through Glue's read-only RBAC APIs; if Glue is unreachable, that validation is skipped (fail-open). CD does not read the `roles` or `admin_users` tables directly.
- **Notification bot** (`notify_bot_id`): a bot to notify on approval request / result.
- **Rollback approval** (`require_rollback_approval`, default on): whether rollbacks also require approval.

When a deployment matches a rule, the backend creates a `cd_approvals` ticket (`pending`) and notifies approvers. The state machine is `pending → approved → deploying → deployed / failed`, plus `rejected` and `cancelled`. Approval is an atomic DB transition. A non-scheduled ticket remains `approved` until the requester calls `POST /api/approvals/{id}/execute` or `POST /api/approvals/{id}/execute-stream`; a scheduled ticket is executed by the scheduler when `scheduled_at` is due. Approval itself does not enqueue automatic background execution.

> **Four-eyes principle (since v1.5.2)**: a requester cannot approve or reject their own approval ticket (`super_admin` included); another user with approval permission must handle it. Deployment execution still uses the requester's identity.

### Rollback (回滚)

Rollback re-deploys a previous successful version. It is triggered from the deploy page and goes through the same approval gate (when enabled):

- **Native rollback** (kubectl / helm / argocd): `kubectl rollout undo`, `helm rollback --wait`, or the ArgoCD `rollback` API.
- **Replay rollback** (fluxcd / ssh / compose): reuses the previous successful deployment's stored parameter snapshot (`params_json` in `cd_deploy_logs`).

Rollback streams live logs over SSE (`POST /api/deploy/rollback-stream`). Legacy deployments created before v1.5.0 lack a parameter snapshot and cannot be rolled back.

## 7. Security

### Password Encryption

Server passwords and SSH private keys are encrypted with Fernet symmetric encryption using the `SECRET_KEY` in `.env` (generate with `openssl rand -base64 32`). When empty, a key is auto-generated on first run into a `.cd_secret_key` file in the application directory (do not commit or delete it) — **bare-metal only**: under `docker compose` the root file system is read-only, that key file cannot be written and `env-check` aborts before startup, so `SECRET_KEY` is mandatory there. Public sample values `devops_cd_2026` / `change_me_to_secret` are rejected and replaced by a random key. **Changing the key makes existing encrypted data undecryptable — server credentials must be re-entered.**

### User Roles

Roles and permissions are managed entirely in CI (Devops-Glue) through the `roles` / `permissions` / `role_permissions` tables. Roles are custom — CD honors whatever roles and permission mappings exist in CI, and provides no account management endpoints of its own (creating/deleting users, changing roles and resetting passwords are all done in CI).

Built-in roles:

| Role | Permissions | Note |
|------|-------------|------|
| `super_admin` | Implicitly holds all CD permissions | Exactly one account; managed by CI |

> The `cd_admin` built-in role from older docs was removed (v1.5.3): it was never seeded by CI (`DEFAULT_ROLES` seeds only `super_admin`/`viewer`) — a leftover from CD's early account-management feature.

All other roles (e.g. `deployer`, `viewer`, or any custom role defined in CI) get their access from the `cd.*` permission keys mapped to the role in CI.

> **CD/CI Login Isolation**: CD obtains the user's comma-separated `systems` value through Glue. A non-empty value must contain `"cd"`; an empty value is accepted only when `ALLOW_EMPTY_SYSTEMS=true` (the shipped `config/app.env` sets `true`, while the code default is `false`). CI manages the full account lifecycle (creating accounts, defining roles, assigning systems).

### Authentication

There is exactly one way in: **Devops-Glue single sign-on**.

- Login: open `/login` and click "Login" → full-page redirect to `/api/auth/oidc/start` → Glue consent page → back to `/api/auth/oidc/callback`; identity and permissions come from Glue's HTTP API, and the request path never reads the shared tables
- Session: an opaque random session token (also set as the `cd_token` HttpOnly cookie; only its SHA-256 digest is stored server-side in `cd_sessions`)
- Logout: POST `/api/logout` revokes the session server-side — the token becomes invalid immediately
- Protected endpoints accept either the `Authorization: Bearer <token>` header or the HttpOnly cookie
- Demotion / disable takes effect within 60 s (lazy revalidation); while Glue is unreachable the last-known-good identity is honoured for 10 minutes, then it fails closed with 503

- Password login and the `AUTH_MODE` switch are gone — OIDC is the only login method; when the contract endpoint cannot be reached, the startup precheck and the deploy gate reject as "contract unreachable"

### Web Shell Permissions & Security Boundary

- The `cd.webshell` permission is **equivalent to all privileges of that server's SSH user**. The Web Shell performs no command-level authorization — what can be executed is entirely decided by the SSH account itself (and the target host's `sudo`/ACL), which is outside CD's control.
- The built-in **dangerous-command blacklist is only a lightweight UX-level interception and warning, not a security boundary**: `bash -c "rm -rf /"`, `rm -rf /tmp/../`, or re-encoding/escaping before execution can all easily bypass it. Do not treat it as a firewall or a least-privilege control.
- The real security boundary should be built on: a controlled, least-privilege SSH account, network isolation / bastion host, and audit logging (CD's deploy/operation logs, plus SSH's own auth logs).
- If command-level restrictions are required, implement them at the target host's SSH account level (e.g. `rbash`, a restricted `PATH`, or a `sudoers` whitelist) rather than relying on the front-end blacklist.

## 8. CI Build Management Integration (optional)

The CD system adds a **Build Management** panel that calls the Devops-Glue (CI) API over HTTP, enabling Jenkins/GitLab CI build triggering, build history, and build logs directly from the CD dashboard.

### Setup

1. Create an API token in the CI system's **API Management** (grant the required scopes, e.g. `build.read`, `build.write`), then configure it in `.env`:
   ```
   CI_API_URL=http://ci-host:8080
   CI_API_TOKEN=dg_xxx
   ```
   Without an API token, you can fall back to admin account login (not recommended):
   ```
   CI_API_URL=http://ci-host:8080
   CI_ADMIN_USER=admin
   CI_ADMIN_PASS=your_ci_password
   ```
2. Restart the CD service. In account mode the JWT token from CI is fetched and cached automatically; API token mode needs no login/caching.
3. Open CD → **Build Management**, pick a CI project, and trigger a build.

### How it works

- `backend/services/ci_client.py` supports two auth modes: API token (fixed Bearer token, no login) and account (JWT token cache, auto-refreshing before expiry). Requests are retried with exponential backoff on failure.
- Data ownership: CD does not read CI database tables directly (`ci_pipeline_artifacts` / `ci_job_git_map`, etc.); mappings, tags, pipelines, and build records are all fetched via the CI HTTP API. CD only maintains its own `cd_*` tables locally.
- Build history and build logs are fetched in real time via the CI API and are not persisted locally in CD.

## 9. Webhook Receiver Endpoint & Security Policy

v1.2.2 introduces the **Webhook Receiver Endpoint**, used to receive external events such as "CI build complete" or "deploy success", with optional auto-forwarding to notification bots.

### Receiver Endpoint (public, no login required)

```
POST /api/webhooks/receive/{token}
Content-Type: application/json
```

**Jenkins example (Pipeline post block):**
```bash
curl -s -S -X POST "http://cd-host:8081/api/webhooks/receive/42kYUmGU0yZHMiXdusSNb0lckWx43cna" \
  -H "Content-Type: application/json" \
  -d "{\"project\":\"$JOB_NAME\",\"tag\":\"$TAG\",\"image\":\"$IMAGE:$TAG\",\"built_at\":\"$(date +'%Y%m%d%H%M%S')\"}"
```

> ** Important**: The `-d` JSON string must be wrapped in **double quotes** so shell variables are expanded. Single quotes will cause `$JOB_NAME`, `$TAG`, `$(date)` to be sent as literals. Prefer `jq` to safely build JSON and avoid quoting hell.

### Recommended Payload Fields (no strict validation; unknown fields are stored as-is)

| Field | Description | Template Placeholder |
|-------|-------------|:--------------------:|
| `project` | Project / Job name | `{project}` |
| `tag` | Build tag | `{tag}` |
| `image` | Full image with tag | `{image}` |
| `built_at` / `time` | Build timestamp | `{time}` / `{built_at}` |
| `status` | Build status success/failure | `{status}` |
| `target` | Deploy target | `{target}` |
| `mode` | Deploy mode | `{mode}` |

### Creating a Webhook

1. Navigate to CD → **Notification Mgmt → WebHook** page (requires `cd.notification-manage` permission)
2. Click **+ Create Webhook**, fill in the name, optionally link a Bot (linked bots auto-forward events)
3. After creation, a 32-char random token is generated. Compose the receiver URL:
   ```
   http://<cd-host>:8081/api/webhooks/receive/<token>
   ```
4. Configure this URL in Jenkins Pipeline post steps or GitLab CI post-build scripts.

### Security Policy

| Item | Description |
|------|-------------|
| **Token length** | 32 chars (`secrets.token_urlsafe(24)`), long enough to prevent brute-force enumeration |
| **Token uniqueness** | Database UNIQUE index — duplicates cause conflicts |
| **Method behavior** | Only POST is registered. GET falls through to the SPA handler and returns 200 HTML; it does not trigger a webhook event |
| **Enable / Disable** | Disabled webhooks return 404 directly, allowing temporary off-lining without deletion |
| **Event size** | Request bodies are capped at 1 MiB (1,048,576 bytes); larger payloads return 400 `errors.webhook_payload_too_large`. Large logs should be queried via the Build Logs API |
| **Auto-forward failure degradation** | Bot forward failure **never blocks event persistence** — administrators can retry manually from the UI |
| **Bot template placeholder mismatch** | Gracefully falls back to default key-value format, then to raw JSON dump — never crashes |
| **Link-bot permission** | Create/Edit requires `cd.notification-manage` permission; receiver endpoint is unauthenticated (token-based only) |
| **SSRF protection** | Bot webhook URL validation: exact or suffix domain matching, preventing subdomain bypass (e.g. `eviloapi.dingtalk.com`) |

### Event Management

- From a webhook row, click **View Events** to browse paginated history in the events dialog (default 20/page, max 100)
- Delete single events, or manually forward to any Bot
- Auto-forwarded events are marked `forwarded=1` with `forwarded_at` timestamp
- Recommend periodically purging large old events via `DELETE /api/webhooks/events/{id}` to avoid `cd_webhook_events` table bloat
