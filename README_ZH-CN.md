# Devops-Glue CD

FastAPI 持续部署服务，与 [Devops-Glue API](https://gitee.com/jeanslw/devops_glue.git) 配套使用，将 Docker 镜像部署到 Docker、Podman 或 Kubernetes 集群。

[![Releases](https://img.shields.io/github/v/release/jeanslw/Devops_CD?style=flat-square&label=Release)](https://github.com/jeanslw/devops_cd/releases/latest)
[![CI Pipeline](https://github.com/jeanslw/Devops_CD/actions/workflows/ci.yml/badge.svg)](https://github.com/jeanslw/Devops_CD/actions/workflows/ci.yml)
[![Security Check](https://github.com/jeanslw/Devops_CD/actions/workflows/security.yml/badge.svg)](https://github.com/jeanslw/Devops_CD/actions/workflows/security.yml)
[![Last Commit](https://img.shields.io/github/last-commit/jeanslw/Devops_CD?style=flat-square&label=Last%20Commit)](https://github.com/jeanslw/Devops_CD/commits/main/)
[![Docker Tag](https://img.shields.io/docker/v/jeanslw/devops-cd/latest?label=version&logo=docker)](https://hub.docker.com/r/jeanslw/devops-cd/tags)
[![Docker Pulls](https://img.shields.io/docker/pulls/jeanslw/devops-cd)](https://hub.docker.com/r/jeanslw/devops-cd)
[![Paired](https://img.shields.io/badge/依赖-Devops_Glue-green?logo=php)](https://gitee.com/jeanslw/devops_glue)

✅ DevOps-Glue API：多 Git 平台 + 多 CI 通道 + Docker仓库 → 全搞定!
✅ 从 CI 构建到 CD 部署, 全流程覆盖

**[英文版](README.md)**

![系统概览](docs/Images/system_info_zh.png)
![运行状态](docs/Images/system_running_zh.png)


## 基础

- **主页**：https://github.com/jeanslw/devops_cd.git 或 https://gitee.com/jeanslw/devops_cd.git
- **语言**：Python 3.10+
- **框架**：FastAPI + uvicorn
- **前端**：Vue 3 + Vite + Vue Router 4 + xterm.js 5.3
- **数据库**：SQLite / MySQL 8.0+ / MariaDB 10.4+
- **端口**：默认 8081，可在 `.env` 中设置 `PORT` 修改
- **容器引擎**：目标机支持 Docker 与 Podman；Compose 使用 `docker-compose` / `docker compose`，或 `podman compose` / `podman-compose`
- **认证**：Devops-Glue 单点登录（唯一登录方式），身份与权限经 Glue API 获取。
<details>
## <summary>快速开始</summary>

```bash
git clone https://github.com/jeanslw/devops_cd.git
cd devops_cd
python -m venv venv

# Linux / macOS
source venv/bin/activate

# Windows
venv\Scripts\activate

pip install -r requirements.txt

# 配置 .env（部署配置：数据库 / Harbor / CI 凭据 / SECRET_KEY）
cp .env.example .env
# DB_DRIVER=sqlite（默认）
# 或 DB_DRIVER=mysql（CD 独立库或与 PHP API 共库，适用于并发写入场景）
# SECRET_KEY：裸机可留空（自动生成 .cd_secret_key）；docker compose 必填（只读容器写不出密钥文件），
#            用 openssl rand -base64 32（见 docs/ADMIN_MANUAL_ZH.md）
# 业务参数（超时 / 缓存 TTL / 间隔 / 监控开关等）在 config/app.env，包含默认值，可按部署环境调整
# 认证：Devops-Glue 单点登录（OIDC）⇒ 需在 .env 配置 OIDC_ISSUER / CD_OIDC_SECRET / CD_OIDC_REDIRECT_URI

python main.py
# 访问 http://localhost:8081
```

### Docker / Podman Compose 部署

```bash
cp .env.example .env
# 业务参数在 config/app.env（已随镜像发布）；要覆盖某项就加进 .env，再重建服务（无需 --build）
docker compose up -d --build
# 或：Podman 4.7.0+，并以 Docker Compose v2.2.0+ 作为外部 provider
podman compose up -d --build
# 访问 http://localhost:8081
```

Podman 部署请用 `podman compose version` 核对 provider。正式版 `podman-compose` v1.6.0 不支持本仓库依赖 `env-check` 成功退出的 fail-closed 启动方式，详见[管理员手册](docs/ADMIN_MANUAL_ZH.md#docker-compose)。
</details>
> **SQLite 模式注意**：CD 可用独立 SQLite 文件；随仓库提供的 `docker-compose.yml` 已挂载可写的 `cd_data:/data` 卷，在根 `.env` 设置 `DB_DRIVER=sqlite` 与 `DB_PATH=/data/data.db` 即可。若与 Devops-Glue API 共用同一个文件，需把命名卷替换为指向同一宿主机目录的绑定挂载（如 `config/data:/data:rw`），让两个容器访问同一文件；容器根文件系统为只读。CD 与 PHP API 存在并发写入时可考虑 MySQL 或 MariaDB 10.4+；SQLite 在该场景下可能出现写锁争用。

## 文档

- [用户手册](docs/USER_MANUAL_ZH.md)
- [管理员手册](docs/ADMIN_MANUAL_ZH.md)
- [常见问题](docs/FAQ_ZH.md)
- [更新日志](docs/CHANGELOG_ZH.md)
- [架构图](docs/ARCHITECTURE_ZH.md)

## 相关项目

- **Devops-Glue** — CI 服务 ([GitHub](https://github.com/jeanslw/Devops-Glue) | [Gitee](https://gitee.com/jeanslw/devops_glue))

## 许可证

MIT

## 联系方式

- 问题与 PR：[GiteeIssues](https://gitee.com/jeanslw/devops_cd/issues)
- 邮箱：jeanslw@qq.com