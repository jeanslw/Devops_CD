# Devops-Glue CD

A FastAPI-based continuous deployment service that works alongside [Devops-Glue API](https://github.com/jeanslw/Devops-Glue.git) to deploy Docker images to Docker, Podman or Kubernetes clusters.

[![Releases](https://img.shields.io/github/v/release/jeanslw/Devops_CD?style=flat-square&label=Release)](https://github.com/jeanslw/devops_cd/releases/latest)
[![CI Pipeline](https://github.com/jeanslw/Devops_CD/actions/workflows/ci.yml/badge.svg)](https://github.com/jeanslw/Devops_CD/actions/workflows/ci.yml)
[![Security Check](https://github.com/jeanslw/Devops_CD/actions/workflows/security.yml/badge.svg)](https://github.com/jeanslw/Devops_CD/actions/workflows/security.yml)
[![Last Commit](https://img.shields.io/github/last-commit/jeanslw/Devops_CD?style=flat-square&label=Last%20Commit)](https://github.com/jeanslw/Devops_CD/commits/main/)
[![Docker Tag](https://img.shields.io/docker/v/jeanslw/devops-cd/latest?label=version&logo=docker)](https://hub.docker.com/r/jeanslw/devops-cd/tags)
[![Docker Pulls](https://img.shields.io/docker/pulls/jeanslw/devops-cd)](https://hub.docker.com/r/jeanslw/devops-cd)
[![Paired](https://img.shields.io/badge/relyon-Devops_Glue-green?logo=php)](https://github.com/jeanslw/devops-glue)

✅ DevOps-Glue API: Multiple Git platforms, multiple CI channels, Docker repositories → all handled! 
✅ From CI building to CD deployment, full process coverage

**[Chinese](README_ZH-CN.md)**

![System Overview](docs/Images/system_info.png)
![System Status](docs/Images/system_running.png)

## Overview

- **Repository**：https://github.com/jeanslw/devops_cd.git or https://gitee.com/jeanslw/devops_cd.git
- **Language**：Python 3.10+
- **Framework**：FastAPI + uvicorn (async)
- **Frontend**：Vue 3 + Vite + Vue Router 4 + xterm.js 5.3
- **Database**：SQLite / MySQL 8.0+ / MariaDB 10.4+
- **Port**: 8081 by default; set `PORT` in `.env` to change it
- **Container engines**: Docker or Podman on target hosts; Compose uses `docker-compose` / `docker compose`, or `podman compose` / `podman-compose`
- **Authentication**: Devops-Glue single sign-on (OIDC), the only login method. Identity and permissions come from the Glue API. 
<details>
## <summary> Quick Start (click to expand)</summary>

```bash
git clone https://github.com/jeanslw/devops_cd.git
cd devops_cd
python -m venv venv

# Linux / macOS
source venv/bin/activate

# Windows
venv\Scripts\activate

pip install -r requirements.txt

# Configure environment (deployment values: database / Harbor / CI credentials / SECRET_KEY)
cp .env.example .env
# DB_DRIVER=sqlite (default; a dedicated .db file works — or share the PHP API's file, e.g. ../php_api/config/data/data.db)
# or DB_DRIVER=mysql (dedicated CD database, or shared with the PHP API; suitable for concurrent writes)
# SECRET_KEY: bare-metal may leave it empty (auto-generates .cd_secret_key); docker compose REQUIRES it
# (read-only container cannot write the key file) — openssl rand -base64 32 (see docs/ADMIN_MANUAL.md)
# Application parameters (timeouts / cache TTLs / intervals / monitoring switch) live in config/app.env with default values
# Authentication: Devops-Glue single sign-on (OIDC) => set OIDC_ISSUER / CD_OIDC_SECRET / CD_OIDC_REDIRECT_URI in .env

python main.py
# Open http://localhost:8081
```

### Docker / Podman Compose

```bash
cp .env.example .env
# Application parameters come from config/app.env inside the image; to override one, add it to .env and recreate the service (no --build needed)
docker compose up -d --build
# Or: Podman 4.7.0+ with Docker Compose v2.2.0+ as the external provider
podman compose up -d --build
# Open http://localhost:8081
```

For Podman, verify the provider with `podman compose version`. Stable `podman-compose` v1.6.0 is not supported for the shipped fail-closed `env-check` dependency; see [Admin Manual](docs/ADMIN_MANUAL.md#docker-compose).
</details>
> **SQLite caveat**：The CD Service can use its own SQLite file; the shipped `docker-compose.yml` already mounts a writable `cd_data:/data` volume, so set `DB_PATH=/data/data.db` (uncomment the SQLite `environment` block). If the file is shared with the PHP API, replace the named volume with a bind mount to the same host directory (e.g. `config/data:/data:rw`) so both containers see the same file; the container root filesystem is read-only. For concurrent CD and PHP API writes, consider MySQL or MariaDB 10.4+; SQLite can encounter write contention in this mode.

## Documentation

- [USER_MANUAL](docs/USER_MANUAL.md)
- [ADMIN_MANUAL](docs/ADMIN_MANUAL.md)
- [FAQ](docs/FAQ.md)
- [CHANGELOG](docs/CHANGELOG.md)
- [ARCHITECTURE](docs/ARCHITECTURE.md)

## Related Projects

- **Devops-Glue** — CI service ([GitHub](https://github.com/jeanslw/Devops-Glue) | [Gitee](https://gitee.com/jeanslw/devops_glue))

## Contact
PR：[GitHub Issues](https://github.com/jeanslw/Devops_CD/issues)
For feature requests or bug reports, open an issue on the GitHub repository, or email: jeanslw@gmail.com