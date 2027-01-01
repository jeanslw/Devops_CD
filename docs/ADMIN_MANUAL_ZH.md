# Devops-Glue CD — 管理员配置手册

> 面向系统管理员：环境要求、配置说明、部署运维。

## 1. 环境要求

### Python 依赖

| 组件 | 版本 | 说明 |
|------|------|------|
| Python | 3.10+ | 运行环境 |
| fastapi | 0.115+ | Web 框架 |
| uvicorn | 0.34+ | ASGI 服务器 |
| paramiko | 3.5+ | SSH / SFTP 连接 |
| pymysql | 1.1+ | MySQL 驱动 |
| pydantic-settings | 2.0+ | 环境配置管理 |
| requests | 2.31+ | HTTP 客户端 |
| python-multipart | 0.0.9+ | 文件上传 |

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

### 前端

| 组件 | 说明 |
|------|------|
| Vue 3 + Vite | 主控制台 SPA |
| Vue Router 4 | 前端路由（Web History 模式） |
| vue-i18n 11 | 国际化（中/英文切换） |
| xterm.js 5.3 | Web Shell 终端（按需加载） |

### 服务器端（可选）

| 组件 | 说明 |
|------|------|
| Docker / Podman + Compose 提供者 | 单机 & Compose 部署目标（`docker-compose`、`docker compose`、`podman compose` 或 `podman-compose`） |
| Kubernetes 1.19 ~ 1.31 | K8s 集群（详见 K8s 版本策略） |
| metrics-server | 资源监控前置依赖 |
| Argo CD v2.9+ / Flux CD | GitOps CD（可选） |
| Helm 3+ | K8s 包管理（可选） |
| Ansible | 自动化部署（可选） |
| MySQL 8.0+ / MariaDB 10.4+ | 数据库（推荐生产环境） |

## 2. 配置说明（两个文件）

配置分两层，不要混：

| 文件 | 放什么 | 谁维护 |
|------|--------|--------|
| 项目根 `.env` | **部署配置**：数据库连接、SECRET_KEY、Harbor / CI 凭据、监听地址、TZ、反代跳数 | 每个部署环境各自填（`cp .env.example .env`） |
| `config/app.env` | **业务参数**：超时 / 缓存 TTL / 间隔 / 截断 / 命名空间 / 角色等 | 随版本发布、已带合理默认值，一般不用改 |

优先级：**进程环境变量 > 根 `.env` > `config/app.env` > 代码默认值**。想临时覆盖某个业务参数，直接写进根 `.env`（Docker 下由 compose 注入容器）即可，**无需重建镜像**。

### 2.1 部署配置：项目根 `.env`

```env
# ── 数据库（必填，指向 CD 表所在的库：与 Glue 共库或 CD 专用库均可）──
DB_DRIVER=sqlite
DB_PATH=config/data/data.db      # 裸机；容器内使用 /data/data.db（可写的 cd_data 卷）
# mkdir -p config/data && chown 1000:1000 config/data
# MySQL 模式（推荐生产环境）：
# DB_DRIVER=mysql
# DB_HOST=127.0.0.1
# DB_PORT=3306
# DB_NAME=devops_cd
# DB_USER=root
# DB_PASS=

# ── 镜像仓库凭据（地址 / 类型由 Glue 契约下发，本地不再配置）──
# 仓库地址与类型来自 Glue 契约端点 GET /api/integration/services/cd 的 registry_url / registry_type
# （需 Glue ≥ 2.11）；契约不下发凭据，故本地只填访问仓库用的账号密码。
REGISTRY_USER=admin
REGISTRY_PASSWORD=

# ── Glue API（必填：OIDC 身份 / 权限 / 契约闸门全走 Glue API，登录必需）──
CI_API_URL=http://127.0.0.1:8080      # Devops-Glue API 地址（含端口）
CI_API_TOKEN=dg_xxx                   # API Token（dg_ 前缀，服务账号/第三方）
# CI_ADMIN_USER=admin                 # 未配置 token 时回退：CI 系统管理员账号
# CI_ADMIN_PASS=                      # 未配置 token 时回退：CI 系统管理员密码

# ── 加密密钥（openssl rand -base64 32；用于加密 SSH 口令/私钥）──
# docker compose 部署必填：容器根文件系统只读，自动生成的 .cd_secret_key 写不进去，env-check 会在启动前中止。
# 裸机（非只读）可留空：首次运行自动生成并写入 .cd_secret_key 文件（勿提交、勿删除）。
# 公开示例值 devops_cd_2026 / change_me_to_secret 会被拒绝并回退随机密钥。
SECRET_KEY=

# ── 可信反向代理跳数（已无消费者，仅为兼容旧配置保留）──
TRUSTED_PROXY_HOPS=0

# ── 登录方式（Devops-Glue 单点登录，唯一方式）──
# 以下三项必填，缺任一项时 compose 预检中止启动、裸机启动日志记 ERROR
OIDC_ISSUER=http://glue.example.com        # Glue 对外地址，须与 discovery 的 issuer 完全一致
CD_OIDC_SECRET=                            # 与 Glue oauth_clients['cd']['secret'] 完全一致
CD_OIDC_REDIRECT_URI=http://cd.example.com/api/auth/oidc/callback   # 与 Glue 登记值逐字符一致

# ── 监听地址 / 时区 ──
# 容器默认监听 8081，可在根 .env 中设置 PORT 修改
# HOST=0.0.0.0
# PORT=8081
# TZ=Asia/Shanghai   # 仅在根 .env 中设置时才透传；compose 不注入 TZ
```

### 2.2 业务参数：`config/app.env`（随镜像发布，通常无需修改）

```env
OIDC_REVALIDATE_SECONDS=60  # 惰性复核窗口：已登录会话的停用/降权生效上限（秒）
AUTH_TOKEN_TTL_HOURS=24     # 登录 token 有效期（小时）
ALLOW_EMPTY_SYSTEMS=true    # 放行 systems 为空的用户（代码默认值为 false）
SUPER_ADMIN_ROLE=super_admin
DB_POOL_MAX=10
DB_POOL_MIN=2
SSH_TIMEOUT=30
SSH_KEEPALIVE=30
SSH_AUTO_TRUST=false        # 已废弃，仅为兼容旧配置保留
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
DISPLAY_TIMEZONE=UTC        # 前端展示与定时输入换算；留空 = 浏览器本地时区
LOG_DIR=/data/logs/cd-platform  # 按天轮转的 app.log / access.log / error.log 目录
LOG_RETENTION_DAYS=90       # 保留的每日日志文件数
LOG_TO_STDOUT=true          # 写文件的同时保留控制台输出
NOTIFY_DEFAULT_LANG=en      # 空模板或仅含占位符模板的默认通知语言（en | zh）
```

时间戳与 `scheduled_at` 均按 UTC 存储和比较。`DISPLAY_TIMEZONE` 只控制前端展示与定时输入换算：随镜像的 `config/app.env` 设置为 `UTC`，留空则使用浏览器本地时区。服务端调度不读取 `TZ`。

文件日志按 UTC 午夜在 `LOG_DIR`（`cd_data` 卷挂载于 `/data`）下轮转生成 `app.log`、`access.log`、`error.log`，保留 `LOG_RETENTION_DAYS` 天的文件；`LOG_TO_STDOUT=true` 时同时保留控制台输出。`LOG_DIR` 不可写时跳过文件日志，仅保留控制台输出。

Bot 通知与告警按配置的模板语言输出：模板含中文时输出中文，含英文文案时输出英文，空模板或仅含占位符的模板使用 `NOTIFY_DEFAULT_LANG`（默认 `en`）。告警模板与 Bot 模板的完整变量清单见 `USER_MANUAL_ZH.md` 第 5 节与第 7.3 节。

### 2.3 联合部署（与 Devops-Glue 共用 Docker Compose / `.env`）

Devops-Glue 的 `docker-compose.yml` 内置 `devops-cd` 段（`build: ../devops_cd`，默认注释掉），取消注释即把 CD 纳入同一 compose 项目。该段 `env_file: .env` 直接复用 Glue 根 `.env`；`environment` 仅设置 `PYTHONUNBUFFERED / HOST / PORT`（`CI_API_URL / CI_API_TOKEN` 为注释占位），不覆盖 `SECRET_KEY`。

**可直接共用 Glue 根 `.env` 的变量**（CD 读入后自动忽略与本服务无关的键）：

| 变量 | 说明 |
|------|------|
| `DB_DRIVER / DB_HOST / DB_PORT / DB_USER / DB_PASS` | 共库时直接共用；**拆库部署须在 CD 段 `environment` 里覆盖 `DB_NAME`**（如 `DB_NAME: devops_cd`），不能靠 `env_file`（里面是 Glue 的库名） |
| `REGISTRY_USER / REGISTRY_PASSWORD` | 两服务指向同一镜像仓库，凭据直接共用；标准 registry:2 也用这组凭据。仓库**地址与类型不在此配置**，由 Glue 契约端点下发（需 Glue ≥ 2.11） |
| `SECRET_KEY` | 共用（经 `env_file: .env` 注入；Glue 内置 CD 段不设置、也不强制校验） |
| `CI_API_TOKEN` | 共用：CD 用同一服务 token 调 Glue API |
| `CD_API_TOKEN` | 两端必须同值：CD 校验入站 Bearer，Glue 拉取 deploy-logs 时携带 |
| `DISPLAY_TIMEZONE` | 可选的 CD 覆盖项，仅影响界面展示与定时输入换算；调度与存储仍使用 UTC |
| `LOG_DIR / LOG_RETENTION_DAYS / LOG_TO_STDOUT` | 可选的 CD 覆盖项，分别控制按天轮转日志目录、保留天数（默认 90）与控制台输出 |
| `NOTIFY_DEFAULT_LANG` | 可选的 CD 覆盖项，控制空模板或仅含占位符模板的默认通知语言（`en` 默认，或 `zh`） |

**Glue 专属键，CD 自动忽略**：`DB_ROOT_PASS / CD_BASE_URL / TRUSTED_PROXY_HOPS`。

**CD 专属必填项**（写进 Glue 根 `.env` 即随 `env_file` 注入 CD 容器）：`OIDC_ISSUER / CD_OIDC_SECRET / CD_OIDC_REDIRECT_URI`。

### 2.4 裸机部署所需配置

复制 `.env.example` 为 `.env`，按下表配齐即可（启动步骤见 README「快速开始」：`python -m venv venv` → 安装依赖 → `python main.py`）：

| 分区 | 变量 | 必填？ |
|------|------|--------|
| 数据库 | `DB_DRIVER=sqlite` + `DB_PATH`（或 MySQL 5 项） | 必填 |
| OIDC 单点登录 | `OIDC_ISSUER / CD_OIDC_SECRET / CD_OIDC_REDIRECT_URI` | 必填（缺一项启动记 ERROR，登录页提示缺哪些） |
| Glue API | `CI_API_URL / CI_API_TOKEN` | 必填（登录必需） |
| 镜像仓库凭据 | `REGISTRY_USER / REGISTRY_PASSWORD` | 可选，用于私有仓库登录；未配置时跳过登录并记录告警（仓库地址与类型由 Glue 契约端点下发，不在本地配置） |
| 明文 HTTP 仓库 | `REGISTRY_INSECURE_AUTO` | 可选（默认 `false`：部署前只检测目标引擎是否放行契约声明的 `http://` 仓库 —— Docker 查 `insecure-registries`，Podman 查 `registries.conf`，未放行即中止并输出可复制的修复命令，且不回退 Docker Hub；`true`：CD 备份后向目标机 `/etc/docker/daemon.json`（Docker）或 `~/.config/containers/registries.conf`（Podman）追加放行配置，Docker 必要时 reload/restart） |
| 加密密钥 | `SECRET_KEY` | 可留空：首次运行自动生成 `.cd_secret_key`（勿提交、勿删除） |
| 可选 | `TZ / HOST / PORT / DINGTALK_SECRET / CD_API_TOKEN`（启用 deploy-logs 拉取时必填） | 按需；`PORT` 修改监听端口，默认 8081，`TZ` 仅在根 `.env` 中设置时透传 |

### 2.5 容器引擎（Docker / Podman）

服务器类型包括 `ssh`、`docker`、`podman` 和 `k8s`。新增服务器**没有默认类型**：需显式选择，或在服务器表单点击「探测容器类型」。探测通过 SSH 检查目标机；只发现一种引擎时自动填入，Docker 与 Podman 同时存在时由用户手动选择。Docker 与 Podman 类型服务器都会出现在 Compose 部署页（`deploy_type=compose`）。

| 引擎 | CLI | 目标机使用的 Compose 提供者 |
|------|-----|------------------------------|
| docker | `docker` | 优先 `docker-compose`（v1），没有时用 `docker compose`（v2） |
| podman | `podman` | 优先 `podman compose` 包装器，没有时用 `podman-compose` |

**明文 HTTP 私有仓库**：Glue 契约下发的仓库地址为 `http://` 时，部署前需确认目标引擎已放行。

- Docker：在目标机 `/etc/docker/daemon.json`（或 `daemon.json.d/*.json`）的 `insecure-registries` 中加入仓库地址，然后 reload 或 restart docker。
- Podman：在系统级 `/etc/containers/registries.conf`，或 SSH 用户级（rootless 同样使用）`~/.config/containers/registries.conf` 中加入：
  ```toml
  [[registry]]
  prefix = "reg.example.com:5000"
  location = "reg.example.com:5000"
  insecure = true
  ```
  CD 会读取这些文件；`REGISTRY_INSECURE_AUTO=true` 时备份并追加到用户级文件，无需重启服务。此类仓库的登录与 manifest 查询同时带 `--tls-verify=false`。

**凭据 / authfile**：Podman 登录通过 `--authfile` 写入 `$HOME/.config/containers/auth.json`，Compose 拉取时以 `REGISTRY_AUTH_FILE` 指向同一文件，因此 SSH 用户需对该目录有写权限。Docker 沿用守护进程已有的凭据存储。

**Rootless 注意事项**：CD 以配置的 SSH 用户执行命令，因此生效的是该用户的 `registries.conf` 与 `auth.json`；该用户需能执行 `podman info`、`podman compose`（或 `podman-compose`），并能写入自己的 `~/.config/containers` 目录。Rootless 容器默认不能绑定特权宿主端口，应改用非特权映射端口或在宿主机调整 `net.ipv4.ip_unprivileged_port_start`。

## 3. 数据库说明

> **关键**：CD 只读写自有 `cd_*` 表 —— 可与 Devops-Glue 共用同一个库，也可拆库用 CD 专用库（如 `devops_cd`）；CD 不读取 CI 的任何表，跨服务数据（启用状态、身份、权限、构建/Tag）一律走 Glue 的 HTTP API。启用状态唯一通道为契约端点 `GET /api/integration/services/cd`，问不到按「契约不可达」fail-closed（503 `errors.ci_contract_unreachable`），见下「契约怎么读」。

| 驱动 | 适用场景 | 注意 |
|------|----------|------|
| `sqlite` | 开发/单机测试 | 共库部署时须指向同一个 `.db` 文件，容器需挂载共享卷 |
| `mysql` | 生产环境（推荐）| 避免 SQLite 并发写入问题 |

### CD 表由谁创建（集成服务开关 = 部署闸门）

「CD 启用了没有」由 Devops-Glue 后台「API集成服务」的开关决定：CD 经 Glue 的契约端点 `GET /api/integration/services/cd` 读取该开关上的 `enabled` 与 `provision` 两个值，不再用「表在不在」猜启用状态。

| 契约答复 | CD 的行为 | 未满足时的表现 |
|-----------|-----------|----------------|
| 未启用（`enabled<>1`） | **零 DDL**：不建表、不补列、不补索引 | 登录与所有已持有会话的请求一律 503 `errors.cd_not_enabled`（提示去 CI 后台启用 CD） |
| `enabled=1` + `provision='auto'` | **CD 自动建表**（MySQL 与 SQLite 同理）：首次连库建全 `CD_REQUIRED_TABLES`（当前 14 张）+ 补既有表缺失列 + 补索引 | 表没建全（建表失败、运行期被 DROP 等）→ 503 `errors.cd_not_deployed`（提示重启 CD 即自愈） |
| `enabled=1` + `provision='manual'` | **零 DDL**：只认运维预建的表（MySQL 由管理员导入 `database/init_mysql.sql`） | 缺任何一张 → 503 `errors.cd_not_deployed`（提示导入建表脚本） |

要点：

- **启用动作只在 CI 后台完成**（Devops-Glue →「API集成服务 → 启用」开启 Devops-CD）：CD 不提供自开通入口，也不会因为「表恰好存在」就放行；
- **契约怎么读**：唯一通道为 Glue 的契约端点 `GET /api/integration/services/cd`（现有服务 token 的 `build.read` scope 即可）。问不到（Glue 过旧 404/405、网络/鉴权失败、未配 `CI_API_URL`、响应缺 `enabled` 字段）一律按「契约不可达」fail-closed（503 `errors.ci_contract_unreachable`），不当「未启用」。带缓存窗口（`CI_CONTRACT_TTL`，默认 30s，`0` = 每请求都问），改开关最迟一个窗口生效；
- `provision` 由 CI 在启用那一刻按其迁移模式写入（`DB_AUTO_MIGRATE` 开 → `auto`，关 → `manual`），CD 只读；
- **关闭集成服务只冻结准入**：不 `DROP` / 清空 CD 表，重新启用后历史数据继续可用；
- 闸门覆盖登录、所有已持有会话的请求、公开 Webhook 接收端点、WebShell 握手。OIDC start/callback 中，浏览器导航会以 302 跳转 `/login?error=...`，XHR/脚本请求则返回相应的 503；`/health`、`/api/info`、`/metrics` 保持可用。

**`provision='manual'`（MySQL）**：由管理员手动导入建表脚本 —— 该脚本也是「库结构升级」的手段，必须把**清单 `CD_REQUIRED_TABLES` 里的表建全**（当前 14 张；以后加表/删表，这张清单就是唯一准绳，闸门、错误文案、告警都会自动跟随，不写死张数）：

```bash
mysql -u root -p <目标库名> < database/init_mysql.sql
```

目标库 = CD 表所在的库（共库时为 Glue 的库名，拆库时为 CD 专用库名，如 `devops_cd`）。脚本幂等（`CREATE TABLE IF NOT EXISTS` + `INFORMATION_SCHEMA` 守卫），可安全重复执行；**升级后也请重跑一次**。按当前清单（14 张）导入后该库中会出现以下 CD 表：

| 表名 | 说明 |
|------|------|
| `cd_servers` | 部署目标服务器 |
| `cd_deploy_logs` | 部署记录（含回滚参数快照、`heartbeat_at` 中断恢复心跳） |
| `cd_bots` | 通知机器人 |
| `cd_registry_repositories` | Harbor 仓库元数据 |
| `cd_registry_artifacts` | 制品/Tag 信息 |
| `cd_custom_monitors` | 自定义监控项 |
| `cd_custom_monitor_metrics` | 监控指标定义 |
| `cd_alert_rules` | 告警规则 |
| `cd_config` | 系统配置键值对 |
| `cd_webhooks` | Webhook 接收配置（token + 关联 Bot） |
| `cd_webhook_events` | Webhook 收到的事件记录（原始 payload） |
| `cd_sessions` | 不透明会话 Token（仅存 SHA-256 摘要；logout 删行即时吊销） |
| `cd_approvals` | 部署审批单（状态机：pending → approved → deploying → deployed/failed，另有 rejected/cancelled；`scheduled_at` 定时发布） |
| `cd_approval_rules` | 按项目配置的审批规则（审批人用户/角色） |

CI 改经 HTTP 拉取部署记录，不再读共享视图：`GET /api/integration/deploy-logs`（入站静态 token `CD_API_TOKEN`，`Authorization: Bearer`，常量时间比较）返回 10 个审计列，支持 `project`(模糊) / `status` / `deploy_type`(精确) / `date_from` / `date_to`(含边界，格式 `YYYY-MM-DD`) 筛选与 `page` / `per_page`(≤100) 分页；未传日期时默认返回近 30 天，可用性走状态码（200 可用、401 token 错误、503+error_key CD 不可用）。共享视图 `v_glue_deploy_logs` 已删除。

**`provision='auto'` 时的结构一致性**：auto 模式下 CD 用代码内置的 MySQL 建表 DDL（`backend/database.py::_MYSQL_TABLE_DDL`，索引与缺列迁移清单同源）自动建表，它与 `database/init_mysql.sql` 的**表集合、逐表列集合、索引清单**由 `backend/tests/test_cd_schema_sources.py` 逐项锁定 —— 两种模式（auto 自动建 / manual 手动导入）得到的库结构必须一致，同一个库不存在「两套结构」。

**SQLite 模式下的闸门行为**（开发/单机）：`provision='auto'` 时 CD 表随库自动创建，正常恒放行、开发零摩擦；若运行期有人手工 `DROP TABLE`（例如为了复现问题），闸门会**立刻**对登录与所有操作返回 503（只报警、**不静默补建**），**重启服务即自动建全自愈**。若 CI 侧为 `manual`（`DB_AUTO_MIGRATE=false`）而 CD 用 SQLite，CD 同样**零 DDL**，提示语会说明「由运维补建这些表，或在 Devops-Glue 侧改回自动迁移模式后重新启用」—— 任何情况下提示都按 `provision` 说实话（auto 说重启自愈，manual + MySQL 才说导入建表脚本），不会把运维指向错误的动作。

**另一种 503：契约不可达（与上面区分）**：契约端点问不到（未配 `CI_API_URL` / CI API token、Glue 版本过旧 404/405、网络/鉴权失败、响应缺 `enabled`）时，登录与各接口返回 503 `errors.ci_contract_unreachable`（`error_params` 带 `reason`）。这类要**排查 Glue / `CI_API_URL` / CI API token**，不是「未启用」也不是「库坏了」。

**另一种 503：数据库不可用（与上面区分）**：SQLite 库文件只读/磁盘满/被占用、库文件打不开、MySQL 取不到连接时，登录与各接口返回 503 `errors.db_unavailable`（`error_params` 带驱动与底层原因）。这类是**环境**问题 —— 排查连接配置、数据目录写权限、磁盘空间即可，**不要**去重跑建表脚本（那修不了，方向错了）。SQLite 模式请确认数据目录可写、磁盘未满。

## 4. 快速部署

### 直接运行

```bash
cd devops_cd
python -m venv venv
source venv/bin/activate  # Linux/macOS
# venv\Scripts\activate   # Windows

pip install -r requirements.txt
cp .env.example .env
# 编辑 .env 配置数据库与镜像仓库凭据

python main.py
# 访问 http://localhost:8081
```

### Docker Compose

```bash
cp .env.example .env
# 编辑 .env 配置数据库与镜像仓库凭据

docker compose up -d
# 或：Podman 4.7.0+，并以 Docker Compose v2.2.0+ 作为外部 provider
podman compose up -d
# 访问 http://localhost:8081
```

> **Podman 版本与 provider**：`podman compose` 需要 **[Podman 4.7.0+](https://podman-desktop.io/docs/compose/running-compose)**，并由外部 Compose provider 实际解析编排文件。CD 服务容器要求 **Docker Compose v2.2.0+** 作为 provider，可用 `podman --version` 和 `podman compose version` 核对；该基线支持本仓库使用的 `service_healthy` 与 `service_completed_successfully` 启动门槛。
>
> **正式版 `podman-compose` v1.6.0 不支持本 CD 启动路径**：它把 `service_completed_successfully` 映射为 `stopped`，不能保证 `env-check` 失败时阻止 CD 启动。[退出码修复](https://github.com/containers/podman-compose/commit/19bd95e9a1f220fafeb873e489691c75942e9e89)目前仅在开发分支，因此本 fail-closed 路径暂不声明任何正式版 `podman-compose` 为受支持的最低版本。此限制针对 CD 服务自身的容器运行，不影响 CD 将应用自己的 Compose 文件部署到 Podman 目标机。

> **SQLite 注意**：随仓库提供的 `docker-compose.yml` 已挂载可写的 `cd_data:/data` 卷，在根 `.env` 设置 `DB_DRIVER=sqlite` 与 `DB_PATH=/data/data.db` 即可。若与 PHP API 共用同一个 `.db` 文件，需把命名卷替换为指向同一宿主机目录的绑定挂载（如 `config/data:/data:rw`），确保两个容器访问同一文件；容器根文件系统为只读。

#### 与 Devops-Glue 部署关系

CD Service 的 `cd_*` 表可与 Devops-Glue 共库（`devops_glue`），也可用 CD 专用库（如 `devops_cd`），根据是否同主机分为三种方式：

**方式一：同主机合并部署**

将 cd-service 服务块加入 Devops-Glue 的 `docker-compose.yml`，同一 compose 内 DNS 自动互通：

```yaml
# Devops-Glue 的 docker-compose.yml 中追加：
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

`.env` 中设置 `DB_HOST=devops-mysql`（CI 中 MySQL 的容器名）。

**方式二：同主机分开部署**

两个 compose 独立运行在同一台机器上，通过 Docker 外部网络互通：

```bash
# 1. 创建共享网络
docker network create devops-net
```

两个 compose 文件都加入该网络：

```yaml
# CD Service 的 docker-compose.yml
networks:
  devops-net:
    external: true
```

```yaml
# Devops-Glue 的 docker-compose.yml 中追加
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

CD Service 的 `.env` 中 `DB_HOST=devops-mysql`，同一网络内 Docker 内置 DNS 自动解析容器名。MySQL 无需暴露端口到宿主机。

**方式三：分主机部署**

CD Service 和 MySQL 运行在不同机器上。此时无法用 Docker DNS 解析容器名，需要 MySQL 暴露端口并通过宿主机 IP 连接。

Devops-Glue 的 MySQL 需要暴露端口（在 CI 的 compose 中取消注释或添加）：

```yaml
# Devops-Glue 的 docker-compose.yml
services:
  mysql:
    ports:
      - "3306:3306"   # 暴露端口到宿主机
```

同时确认 MySQL 允许远程连接（容器默认允许），并在安全组/防火墙中放行 3306 端口。

CD Service 的 `.env` 设置：

```env
DB_DRIVER=mysql
DB_HOST=192.168.x.x    # MySQL 所在宿主机的 IP
DB_PORT=3306
DB_NAME=devops_glue
DB_USER=root
DB_PASS=your_password
```

> **注意**：分主机部署时，CD Service 的 compose 中 `networks` 可以完全去掉（或用默认 bridge），不依赖 `devops-net`。

### 前端构建

```bash
cd frontend
npm install
npm run build    # 输出到 ../static/
```

## 5. Kubernetes 版本兼容

本项目通过 **SSH + kubectl CLI** 与 K8s 集群交互（不使用 Kubernetes API 客户端），版本兼容面较宽。

| 功能 | 最低版本 | 说明 |
|------|:---:|------|
| 资源监控（kubectl top） | 1.8 | 需安装 **metrics-server** |
| Pod/Node 信息展示 | 1.2 | kubectl get -o custom-columns |
| kubectl apply / rollout | 1.2 | 基础部署操作 |
| Helm 部署 | 3.0+ | Helm CLI，与 K8s 版本解耦 |
| Argo CD 部署 | 2.9+ | REST API，与 K8s 版本解耦 |
| Flux CD 部署 | 0.x / 2.x | kubectl patch，与 K8s 版本解耦 |

这里没有按 K8s 次版本维护验收矩阵。部署前应在目标集群验证所选模式使用的命令；早期 JSONPath 字段与集群 API 可能存在差异。

> K8s 1.24+ 移除了 dockershim。使用 containerd/CRI-O 的集群，`docker stats` 不可用（不影响 `kubectl top pods`）。

### K8s 部署模式详解

Devops-Glue CD 支持四种 K8s 部署模式，每种模式的工作原理和 CD 角色不同：

#### kubectl 模式（直接部署）

**原理**：CD 通过 SSH 连接到 K8s 节点/跳板机，用 `kubectl apply` + `rollout restart` 直接操作集群。

**CD 做了什么**：
1. 通过 SSH 连接目标服务器（CD 配置的 K8s 节点或有 kubectl 的跳板机）
2. 读取远程 YAML 文件（或下载 URL YAML），将 `{IMAGE}:{TAG}` 替换为实际镜像
3. `kubectl apply -f` 上传并应用 YAML 到集群
4. `kubectl rollout restart deployment/<name>` 触发滚动重启
5. `kubectl rollout status` 等待部署完成（默认 120s 超时）
6. 验证新旧 Pod 变化，判断部署成败

**适用场景**：没有 GitOps 工具的纯 kubectl 运维环境，团队习惯直接 apply YAML。

**前置要求**：
- 目标服务器已配置好 kubeconfig（~/.kube/config）
- 服务器上 kubectl 版本与集群兼容
- YAML 模板中包含 `{IMAGE}:{TAG}` 占位符

#### Argo CD 模式

**原理**：CD 通过 Argo CD REST API 远程更新 Application 的镜像参数，然后触发 Sync，由 Argo CD 完成实际的 GitOps 部署。

**CD 做了什么**：
1. 调用 Argo CD API `GET /api/v1/applications/<name>` 查找 Application（找不到则遍历所有 App 按镜像名匹配）
2. 根据 Application 类型选择更新策略：
   - **Helm**：patch `spec.source.helm.parameters` 中的 `image.tag`
   - **Kustomize**：patch `spec.source.kustomize.images` 中的 `newTag`
3. 调用 API `PUT /api/v1/applications/<name>` 提交更新
4. 调用 API `POST /api/v1/applications/<name>/sync` 触发 Argo CD 同步
5. 轮询 Application 状态（`/api/v1/applications/<name>`），等待 Health = "Healthy"（最多 60s）
6. 根据 Health/Sync 状态判断部署成败

**适用场景**：已使用 Argo CD 做 GitOps 的团队，CD 仅作为 Argo CD 的"触发器"，不直接操作集群。

**前置要求**：
- Argo CD 已部署并可通过 HTTPS 访问
- CD 能获取 Argo CD 的 API Token（通过服务器的 password 字段传入）
- Application 已存在，且配置了 Helm/Kustomize 的镜像参数

**CD 不做的事**：
- 不直接操作 kubectl
- 不创建/修改 Argo CD Application
- 不管理 Git 仓库或 Helm Chart

#### Flux CD 模式

**原理**：CD 通过 SSH + kubectl 直接 patch Flux CD 的 HelmRelease/Kustomization 资源，触发 Flux reconcile，由 Flux 完成实际的部署。

**CD 做了什么**：
1. 通过 SSH 连接 K8s 节点
2. 按部署表单显式填写的资源名与类型查找 HelmRelease/Kustomization，不扫描命名空间按镜像名猜测目标
3. 用 `kubectl patch` 更新镜像 tag：
   - **HelmRelease**：patch `spec.values.image.tag`
   - **Kustomization**：patch `spec.images[].newTag`
4. 用 `kubectl annotate` 设置 `reconcile.fluxcd.io/requestedAt` 注解，请求 Flux 执行协调
5. 轮询等待 Flux 反应（最多 90s）：
   - 检测新 Pod 出现或旧 Pod 终止
   - 检查 Flux 资源的 Ready condition 是否报错
6. 找到对应的 Deployment 名，执行 `kubectl rollout status` 等待滚动完成
7. 根据 rollout status 结果判断部署成败

**适用场景**：已使用 Flux CD 做 GitOps 的团队，CD 作为 Flux 的"触发器"，通过 kubectl patch + annotate 实现快速迭代。

**前置要求**：
- Flux CD 已部署在 `flux-system` namespace
- 集群可通过 SSH + kubectl 访问
- HelmRelease/Kustomization 资源已存在，且引用了正确的镜像

**CD 不做的事**：
- 不直接创建 Pod/Deployment
- 不管理 Git 仓库
- 不安装/配置 Flux CD

#### 三种模式对比

| 对比项 | kubectl | Argo CD | Flux CD |
|--------|---------|---------|---------|
| 集群交互方式 | SSH + kubectl CLI | REST API（HTTPS） | SSH + kubectl CLI |
| 部署执行者 | CD 直接执行 kubectl | Argo CD 执行 | Flux CD 执行 |
| 镜像更新方式 | 渲染 YAML → apply | API patch Application 参数 | kubectl patch HelmRelease/Kustomization |
| 触发方式 | 直接 apply | API 调用 sync | annotate 触发 reconcile |
| 完成判定 | `kubectl rollout status` | 轮询 Argo CD Health/Sync | 检查 Flux Ready 与 rollout status |
| 网络要求 | 能 SSH 到 K8s 节点 | 能访问 Argo CD HTTPS | 能 SSH 到 K8s 节点 |
| 额外组件 | 无 | Argo CD + Token | Flux CD + kubectl |
| 适合团队 | 传统 kubectl 运维 | Argo CD GitOps | Flux CD GitOps |

## 6. 审批与回滚

### 审批规则

部署可被审批流程管控。规则存于 `cd_approval_rules`，在「审批中心」中管理（需 `cd.deploy.approve` 权限）：

- **项目范围**：规则作用于指定项目（逗号分隔多个）或 `*` 全局默认。
- **启用**：总开关。
- **目标环境**（`require_envs`）：逗号分隔的环境标签；仅当目标服务器命中至少一个标签时才需审批。留空表示所有环境都需审批。
- **审批角色**（`approver_role`，默认空 = 仅按显式审批人审批）与/或**显式审批人**（`approvers`，逗号分隔用户名，优先于角色）。保存时通过 Glue 的 RBAC 只读 API 校验角色与用户引用；Glue 不可达时跳过该校验（fail-open）。CD 不直读 `roles` 或 `admin_users` 表。
- **通知机器人**（`notify_bot_id`）：审批请求/结果通知的机器人。
- **回滚审批**（`require_rollback_approval`，默认开启）：回滚是否也需审批。

命中规则的部署会生成 `cd_approvals` 审批单（`pending`）并通知审批人。审批状态机为 `pending → approved → deploying → deployed / failed`，另有 `rejected`、`cancelled`。批准在数据库中原子完成。非定时单批准后停留在 `approved`，由申请人调用 `POST /api/approvals/{id}/execute` 或 `POST /api/approvals/{id}/execute-stream` 执行；定时单由调度器在 `scheduled_at` 到点时执行。批准操作本身不会把部署加入自动后台执行队列。

> **四眼原则（v1.5.2 起）**：申请人不能批准或驳回自己发起的审批单（`super_admin` 也不例外），必须由另一位具备审批权限的用户处理；部署执行仍使用申请人身份。

### 回滚

回滚用于重新部署上一版成功版本。从部署页触发，同样经过审批闸门（若启用）：

- **原生回滚**（kubectl / helm / argocd）：`kubectl rollout undo`、`helm rollback --wait` 或 ArgoCD `rollback` API。
- **重放回滚**（fluxcd / ssh / compose）：复用上一版成功部署存储的参数快照（`cd_deploy_logs.params_json`）。

回滚通过 SSE 实时流式输出日志（`POST /api/deploy/rollback-stream`）。v1.5.0 之前的老部署记录无参数快照，无法回滚。

## 7. 安全配置

### 密码加密

服务器密码和 SSH 私钥通过 Fernet 对称加密存储，密钥来自 `.env` 的 `SECRET_KEY`（建议 `openssl rand -base64 32`）。留空时自动生成并写入程序目录下的 `.cd_secret_key` 文件（该文件勿提交、勿删除）——**仅限裸机**：`docker compose` 部署的容器根文件系统只读，密钥文件写不进去且 `env-check` 会在启动前中止，因此 compose 下 `SECRET_KEY` 为必填。公开示例值 `devops_cd_2026` / `change_me_to_secret` 会被拒绝并回退随机密钥。**密钥变更后存量加密数据将解密失败，需重新录入服务器凭据**。

### 用户角色

角色与权限全部由 CI（Devops-Glue）的 `roles` / `permissions` / `role_permissions` 表统一管理，角色可自定义。CD 完全按 CI 中的角色和权限映射鉴权，自身不提供账号管理接口——创建/删除用户、修改角色、重置密码均在 CI 侧完成。

内置角色：

| 角色 | 权限 | 说明 |
|------|------|------|
| `super_admin` | 隐含拥有全部 CD 权限 | 全局唯一账号，由 CI 管理 |

> 旧文档中的 `cd_admin` 内置角色已移除（v1.5.3）：该角色从未被 CI 种子（`DEFAULT_ROLES` 仅 `super_admin`/`viewer`），是 CD 早期账户管理功能的残留。

其他角色（如 `deployer`、`viewer` 及在 CI 中新建的任意自定义角色）的访问能力，均来自该角色在 CI 中映射的 `cd.*` 权限键。

> **CD/CI 登录隔离**：CD 通过 Glue 获取用户逗号分隔的 `systems` 值。非空时必须包含 `"cd"`；为空时仅在 `ALLOW_EMPTY_SYSTEMS=true` 下放行（随镜像的 `config/app.env` 设置为 `true`，代码默认值为 `false`）。账号全生命周期（建号、角色定义、systems 分配）均由 CI 管理。

### 认证

登录方式只有一种：**Devops-Glue 单点登录**。

- 登录：浏览器访问 `/login` 点「登 录」→ 整页跳转 `/api/auth/oidc/start` → Glue 授权页 → 回跳 `/api/auth/oidc/callback`；身份与权限经 Glue HTTP API 获取，请求路径不读共享表
- 会话：不透明随机会话 Token（同时写入 `cd_token` HttpOnly cookie；服务端 `cd_sessions` 表只存其 SHA-256 摘要）
- 登出：POST `/api/logout` 服务端吊销会话 —— Token 立即失效
- 受保护端点支持 `Authorization: Bearer <token>` 请求头或 HttpOnly cookie 两种方式
- 放权 / 停用生效上限 60 秒（惰性复核）；Glue 不可达时 10 分钟内按 last-known-good 放行，超过即 503 fail-closed
- 密码登录与 `AUTH_MODE` 开关已删除，OIDC 为唯一登录方式；契约端点问不到时启动预检与闸门按「契约不可达」拒绝

### Web Shell 权限与安全边界

- `cd.webshell` 权限**等同于该服务器 SSH 用户的全部权限**。Web Shell 不做命令级授权，能执行什么完全由 SSH 账号本身（及目标主机的 `sudo`/ACL）决定，不在 CD 管控范围内。
- 内置的**危险命令黑名单只是用户体验层的轻量拦截与提示，不是安全边界**：`bash -c "rm -rf /"`、`rm -rf /tmp/../`、编码/转义后再执行等方式都能轻易绕过，不要把它当作防火墙或最小权限控制来依赖。
- 真正的安全边界应建立在：受控且最小权限的 SSH 账号、网络隔离 / 跳板机、以及审计日志（CD 的部署 / 操作日志、SSH 自身的 auth 日志）。
- 若需在命令层面限制可操作性，请在目标主机的 SSH 账号层面实现（如 `rbash`、受限 `PATH`、`sudoers` 白名单），而非依赖前端黑名单。

## 8. CI 构建管理集成（可选）

CD 系统新增"构建管理"面板，通过 HTTP API 调用 Devops-Glue（CI）接口，实现在 CD 面板直接触发 Jenkins/GitLab CI 构建、查看构建历史和构建日志。

### 配置步骤

1. 在 CI 系统「API 管理」中创建一个 API Token（按需勾选 `build.read`、`build.write` 等 scope），然后在 `.env` 中配置：
   ```
   CI_API_URL=http://ci-host:8080
   CI_API_TOKEN=dg_xxx
   ```
   未配置 API Token 时，可回退到管理员账号登录（不推荐）：
   ```
   CI_API_URL=http://ci-host:8080
   CI_ADMIN_USER=admin
   CI_ADMIN_PASS=your_ci_password
   ```
2. 重启 CD 服务。账号模式下启动时会自动拉取 CI JWT Token 并缓存；API Token 模式免登录、无需缓存/续期。
3. 打开 CD → 「构建管理」页面，选择 CI 项目即可触发构建。

### 工作原理

- `backend/services/ci_client.py` 支持两种认证：API Token 模式（固定 Bearer token，免登录）与账号模式（JWT Token 缓存，过期前自动续期）。请求失败自动重试（指数退避）。
- 数据归属：CD 不直读 CI 数据库表（`ci_pipeline_artifacts` / `ci_job_git_map` 等），映射、tag、pipeline、构建记录均经 CI HTTP API 获取；CD 本地只维护自己的 `cd_*` 表。
- 构建历史、构建日志通过 CI API 实时获取，不在 CD 本地保存。

## 9. Webhook 接收端点 & 安全策略

v1.2.2 新增 **Webhook 接收端点**，用于接收 CI 构建完成、部署成功等外部事件，并可选自动转发到通知机器人。

### 接收端点（公开，无需登录）

```
POST /api/webhooks/receive/{token}
Content-Type: application/json
```

**Jenkins 示例（Pipeline post 段）：**
```bash
curl -s -S -X POST "http://cd-host:8081/api/webhooks/receive/42kYUmGU0yZHMiXdusSNb0lckWx43cna" \
  -H "Content-Type: application/json" \
  -d "{\"project\":\"$JOB_NAME\",\"tag\":\"$TAG\",\"image\":\"$IMAGE:$TAG\",\"built_at\":\"$(date +'%Y%m%d%H%M%S')\"}"
```

> ** 重要**：`-d` 必须用双引号包裹 JSON 字符串，否则 shell 变量不会被展开。单引号会导致 `$JOB_NAME`、`$TAG`、`$(date)` 被当作字面量。建议使用 `jq` 构造 JSON 避免引号陷阱。

### 请求 payload 建议字段（无严格校验，未识别字段原样存储）

| 字段 | 说明 | 模板占位符 |
|------|------|:-----------:|
| `project` | 项目/Job 名 | `{project}` |
| `tag` | 构建 Tag | `{tag}` |
| `image` | 完整镜像（含 Tag） | `{image}` |
| `built_at` / `time` | 构建时间戳 | `{time}` / `{built_at}` |
| `status` | 构建状态 success/failure | `{status}` |
| `target` | 部署目标 | `{target}` |
| `mode` | 部署模式 | `{mode}` |

### 创建 Webhook

1. 进入 CD → 「通知管理 → 📡 WebHook」页面（需 `cd.notification-manage` 权限）
2. 点击「＋ 新建 Webhook」，填写名称、可选关联 Bot（关联后事件自动转发）
3. 创建成功后系统生成 32 字符随机 token，拼接到接收 URL：
   ```
   http://<cd-host>:8081/api/webhooks/receive/<token>
   ```
4. 将该 URL 配置到 Jenkins Pipeline 或 GitLab CI 后处理脚本

### 安全策略

| 项 | 说明 |
|----|------|
| **token 长度** | 32 字符（`secrets.token_urlsafe(24)`），足够防止暴力枚举 |
| **token 唯一性** | 数据库 UNIQUE 索引，重复会冲突 |
| **请求方法行为** | 仅注册 POST；GET 会落入 SPA 兜底并返回 200 HTML，不会触发 Webhook 事件 |
| **启用/禁用** | 被禁用的 Webhook 直接返回 404，便于临时下线不删配置 |
| **事件大小** | 请求体硬上限为 1 MiB（1,048,576 字节）；超限返回 400 `errors.webhook_payload_too_large`。大日志走构建日志 API 查询 |
| **自动转发失败降级** | Bot 转发失败**不影响事件入库**，可在页面手动重试 |
| **Bot 模板占位符不匹配** | 自动回退默认拼接格式，再兜底输出原始 JSON，不崩溃 |
| **关联 Bot 权限** | 创建/编辑 Webhook 需 `cd.notification-manage` 权限；接收端点无鉴权（靠 token） |
| **SSRF 防护** | 通知机器人 Webhook URL 校验：域名精确或后缀匹配，防止子域名绕过（如 `eviloapi.dingtalk.com`） |

### 事件管理

- 在 Webhook 行点击「查看消息」，在「消息记录」弹窗中分页浏览历史事件（默认 20 条/页，最大 100 条）
- 支持删除单条事件、手动转发到任意 Bot
- 自动转发标记为 `forwarded=1`，并记录 `forwarded_at` 时间戳
- 建议定期清理大体积旧事件（`DELETE /api/webhooks/events/{id}`），避免 `cd_webhook_events` 表膨胀
