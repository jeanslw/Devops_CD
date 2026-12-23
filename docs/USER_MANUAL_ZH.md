# Devops-Glue CD — 用户使用手册

> 面向日常使用者：开发、运维、测试人员。涵盖系统概述、部署操作、自定义监控、API 参考。

## 1. 系统概述

Devops-Glue CD 是持续部署服务，与 [Devops-Glue API](https://github.com/jeanslw/Devops-Glue.git) 配套使用，将 Harbor 镜像部署到 Docker、Podman 或 Kubernetes 集群。通过一个统一面板完成项目选择、Tag 确认、部署执行、日志查看和通知推送。

```
CI (Jenkins / GitLab CI / Custom_Push)
  → build + push → Harbor
  → scan-sync → ci_pipeline_artifacts

CD Panel (本项目)
  → 选择项目 + Tag
  → 选择部署模式 + 目标服务器
  → SSH / API 执行部署
  → 实时日志输出
  → 写入 cd_deploy_logs
  → Webhook 通知（钉钉/企微/自定义）
```

## 2. 功能概览

| 模块 | 功能 |
|------|------|
| 项目部署 | 选择 CI 项目 → 选择 Tag → 选择部署模式 → 执行部署 |
| 部署模式 | SSH 命令、Ansible、Docker/Podman 上的 Compose、K8s kubectl/Helm/ArgoCD/FluxCD |
| CI 构建管理 | 通过 HTTP 代理 CI API 触发 Jenkins/GitLab CI 构建、查看构建历史和构建日志 |
| Webhook 接收/转发 | 接收 CI 构建完成等事件，自动转发到钉钉/企微/自定义机器人，支持事件历史分页浏览 |
| 资源监控 | CPU、内存、磁盘、Docker/Podman 容器、K8s 节点/Pod 状态监控 |
| 自定义监控 | 通过 SSH 执行自定义命令，将 CSV/KV/JSON 输出解析为自定义指标 |
| 告警通知 | 资源阈值告警，钉钉/企微/自定义 Webhook 推送 |
| 部署审批 | 按项目配置审批规则，命中即生成审批单排队：批准/驳回/撤回、定时发布、红点提醒，申请人凭单执行（SSE 实时日志）|
| Web Shell | 浏览器内 SSH 终端，支持 SFTP 文件上传 |
| 制品仓库 | Harbor 镜像浏览、漏洞扫描 |
| 服务器管理 | 服务器增删改查，Tag 标签分组，SSH/Docker/Podman/K8s 类型；容器类型可探测主机自动识别 |

## 3. 部署模式

| 部署类型 | 模式 | 说明 |
|----------|------|------|
| SSH 单机 | 自定义命令 | Shell 脚本，支持 `{image}` `{tag}` `{project}` 占位符 |
| SSH 单机 | Ansible Playbook | `ansible-playbook -e image={image} -e tag={tag}` |
| Compose（Docker / Podman） | 远程 YAML | 更新远程 `.env` 中的 `IMAGE`/`TAG` → 执行 Compose up（`docker-compose` / `docker compose` / `podman compose` / `podman-compose`） |
| Compose（Docker / Podman） | 在线编写 | 目标目录须已存在 → 预检 → SFTP 上传 compose YAML → 启动 |
| K8s kubectl | SSH | 默认 `kubectl set image`；YAML `apply` 为高级模式 |
| K8s Helm | SSH kubectl | `helm upgrade --install` + 版本验证 |
| K8s Argo CD | REST API | PUT image → sync → 轮询 Healthy |
| K8s Flux CD | SSH kubectl | PATCH 资源 → wait ready |

### 回滚

当部署出问题时，你可以直接在部署页回滚到上一版成功版本：

- **K8s kubectl / helm / argocd**（「回滚一步」）：执行集群原生回退 —— `kubectl rollout undo`、`helm rollback --wait` 或 ArgoCD `rollback` API，以上一次成功部署为上下文。
- **回滚到指定 tag**（「回滚到 tag」）：以所选 tag 重新执行上一版成功部署（所有模式通用）。
- **ssh / compose / fluxcd**（无原生回退命令）：复用上一版不同 tag 成功部署的参数快照重放。

回滚日志为 SSE 实时流式输出。若为回滚启用了审批，回滚会在执行前进入审批队列。老部署记录（v1.5.0 前）无参数快照，无法回滚。

## 4. 自定义资源监控

> 通过 SSH 在目标服务器执行任意命令，将输出解析为结构化指标。支持 CSV（表头+行）、KV（key=value）、JSON 三种格式。

### 4.1 配置步骤

1. 进入「⚙️ 自定义资源」页面
2. 填写**资源名称**、**监控命令**、选择**输出格式**
3. 添加**指标**：指定字段名（field_key）、指标名、单位
4. 选择**目标服务器**（SSH、Docker 或 Podman 类型）
5. 点击「🧪 测试」验证解析结果

### 4.2 使用示例

**磁盘空间监控：**
```bash
LANG=C df -h --type=ext4 --type=xfs
```
格式：自动检测 → 指标：`Use%`（%）、`Avail`（GB）

**GPU 监控：**
```bash
nvidia-smi --query-gpu=index,name,temperature.gpu,fan.speed --format=csv
```
格式：CSV → 指标：`temperature.gpu`（°C）、`fan.speed`（%）

**内存监控：**
```bash
free -m
```
格式：自动检测 → 指标：`used`（MB）、`available`（MB）

**进程数监控：**
```bash
ps aux | wc -l
```
格式：自动检测（单值，无需配置指标）

### 4.3 故障排查

如果测试结果数值显示 `—`：
- 展开「原始输出 ▾」查看实际表头
- 确认 `field_key` 与表头**精确匹配**（区分大小写）
- 中文环境建议在命令前加 `LANG=C` 强制英文输出
- 解析面板会显示**诊断信息**，列出可用表头和配置的 key 对比

## 5. 告警规则

支持对系统资源、Docker/Podman 容器、K8s Pod、自定义监控指标设置阈值告警。

| 资源类型 | 说明 |
|----------|------|
| CPU | 1 分钟负载 / 核数 |
| 内存 | 已用百分比 |
| 磁盘 | 根分区使用率 |
| Docker/Podman CPU/内存 | 单个容器资源使用 |
| Pod CPU/内存 | K8s Pod 资源使用 |
| 进程 CPU/内存 | Top 进程监控 |
| 自定义 | 自定义监控指标（选择监控项和指标） |

设置阈值后，系统按 `ALERT_CHECK_INTERVAL`（默认 60 秒）周期性检查，超标时通过配置的 Bot 发送通知。

#### 告警模板变量

告警规则的 `template` 可留空，留空使用默认模板。可用变量见告警表单占位提示（`frontend/src/locales/zh.json` 的 `alerts.templatePlaceholder`），代码定义见 `backend/services/notification.py` 的 `ALERT_TEMPLATE_FIELDS`。

| 变量 | 说明 |
|------|------|
| `{time}` | 告警时间（UTC，`YYYY-MM-DD HH:MM:SS`） |
| `{server}` | 服务器名称 |
| `{host}` | 服务器地址 |
| `{resource_name}` | 本地化资源名（如 `内存` / `Memory`） |
| `{resource}` | 同 `{resource_name}` |
| `{value}` | 当前测量值（%） |
| `{threshold}` | 配置的阈值（%） |
| `{name}` | 实体或指标名（容器、Pod、进程、自定义指标） |
| `{type_name}` | 本地化子类型（`Pod` / `容器` / `进程`） |
| `{unit}` | 指标单位 |
| `{raw}` | 原始采集文本 |
| `{entity}` | 实体标签 |
| `{metric}` | 指标名 |

`{resource_name}` 与 `{type_name}` 随模板语言输出：模板含中文时输出中文，含英文文案时输出英文，空模板或仅含占位符时按 `NOTIFY_DEFAULT_LANG` 输出（默认英文）。

## 6. CI 构建管理

「构建管理」菜单通过 HTTP API 代理到 Devops-Glue（CI）接口，实现在 CD 面板直接触发 Jenkins/GitLab CI 构建、查看构建历史和控制台日志。

### 6.1 前置条件

- 管理员已在 `.env` 配置 `CI_API_URL` 和 `CI_API_TOKEN`（或回退的 `CI_ADMIN_USER`/`CI_ADMIN_PASS`）并重启服务（详见《管理员配置手册》§2.4 与 §8）。
- 当前用户有 CD 登录权限（`admin_users.systems` 含 `"cd"`）。

### 6.2 使用流程

1. 左侧菜单进入「构建管理」。
2. 列表展示 CI 项目及最新构建状态。
3. 点击「触发构建」：选择分支/Tag（下拉按「分支」「标签 (Tag)」分组；分支与 Tag 可能重名，故分组区分），可选填写自定义构建变量，提交。若 CI/Git 连接异常或下拉为空，请检查 CI 连通性（`GET /api/ci/health`）。
4. 构建出现在历史列表；点击日志图标查看实时控制台输出（从 CI API 流式获取）。

### 6.3 注意事项

- 构建历史、日志按需从 CI 拉取，CD 不在本地保存副本。
- 写操作通过 CI API 执行，受 CI 系统自身权限控制。

## 7. Webhook 接收与事件转发

「通知管理 → 📡 WebHook」菜单用于创建通过 URL token 鉴权的公开接收端点，供 Jenkins/GitLab CI 等外部系统 POST 构建完成等事件到 CD，并可选择自动转发到通知机器人。

### 7.1 概念说明

| 术语 | 含义 |
|------|------|
| Webhook 配置 | 一条端点定义，含系统生成的 32 字符随机 token 作为 URL 鉴权 |
| 关联 Bot | 可选关联 `cd_bots` 条目，收到事件后自动转发到该机器人 |
| 事件 | 一次 POST 接收到的 payload 记录，含时间戳和转发状态 |

### 7.2 创建 Webhook

1. 进入「通知管理 → 📡 WebHook」→「＋ 新建 Webhook」（需 `cd.notification-manage` 权限）。
2. 填写 **名称**（如 `Jenkins 构建成功`），可选择 **关联通知机器人** 实现自动转发。
3. 保存后系统展示公开端点：
   ```
   https://<cd-host>:8081/api/webhooks/receive/<32 字符 token>
   ```
4. 将端点复制到 Jenkins Pipeline / GitLab CI 后处理脚本，例如：
   ```bash
   curl -s -S -X POST "<endpoint>" \
     -H "Content-Type: application/json" \
     -d "{\"project\":\"$JOB_NAME\",\"tag\":\"$TAG\",\"image\":\"$IMAGE:$TAG\",\"built_at\":\"$(date +'%Y%m%d%H%M%S')\"}"
   ```
   > `-d` 参数必须用 **双引号** 包裹，`$VAR` / `$(cmd)` 才能被 shell 正确展开；推荐用 `jq` 构造 JSON 避免转义错误。

### 7.3 Payload 建议字段

无严格 schema，任意 JSON 均被接受。以下字段在格式化机器人消息时会被自动识别：

`project`、`tag`、`image`、`built_at`（或 `time`）、`status`、`target`、`mode`。

#### Bot 模板变量

自定义 Bot 模板支持以下占位符，可在 Bot 表单占位提示（`frontend/src/locales/zh.json` 的 `bots.templatePlaceholder`）查看，代码定义见 `backend/services/notification.py` 的 `BOT_TEMPLATE_FIELDS`。

| 变量 | 说明 |
|------|------|
| `{time}` | 通知时间（UTC，`YYYY-MM-DD HH:MM:SS`） |
| `{project}` | 项目 / Job 名 |
| `{tag}` | 部署 Tag |
| `{status}` | 部署状态（`✅ Success` / `❌ Failed` / `⚠️ Partial success x/y`） |
| `{image}` | 完整镜像（含 Tag） |
| `{target}` | 部署目标列表 |
| `{mode}` | 部署模式 |

模板含中文时，`{status}` 与 `{mode}` 输出中文；含英文文案时输出英文；空模板或仅含占位符时按 `NOTIFY_DEFAULT_LANG` 输出（默认英文）。

### 7.4 事件浏览与操作

- 在 Webhook 行点击「查看消息」进入分页浏览（默认 20 条/页，最大 100 条）。
- 每条事件展示 `payload`（原始 JSON）、`received_at`、转发状态、`forwarded_at`。
- **手动转发**：选择 Bot 重发任意事件，机器人临时不可达时可事后补救。
- **删除事件**：清理过期或超大 payload。

### 7.5 启用 / 禁用 / 删除

- 列表行上的「禁用」/「启用」按钮可快速停用 Webhook（不删除配置）；禁用的端点一律返回 404。
- 删除 Webhook 会一并删除该端点的所有事件记录。

## 8. 项目结构

```
devops_cd/
├── main.py              # 入口
├── backend/
│   ├── routers/         # API 路由（18 个模块：+ oidc, auth, approvals, webhooks, ci_build）
│   ├── services/        # 业务逻辑层
│   └── deployers/       # 部署器（SSH/Compose/kubectl/ArgoCD/FluxCD/Helm）
├── frontend/            # Vue 3 前端源码
├── static/              # 前端构建产物
├── database/            # 数据库脚本
└── docs/                # 文档
```

## 9. API 参考

### 认证说明

| 标记 | 含义 |
|:----:|------|
| — | 无需认证 |
| ✅ | 需要登录（`Authorization: Bearer <token>` 请求头，或登录时下发的 `cd_token` HttpOnly cookie）|
| 🔑 | 需要登录且具备指定 `cd.*` 权限（权限键见说明栏）|

### 端点列表

| 方法 | 路径 | 认证 | 说明 |
|------|------|:----:|------|
| **系统与认证** | | | |
| GET | `/health` | — | 健康检查 |
| GET | `/api/info` | — | 公开信息（版本、DB 类型/状态、运行时间） |
| GET | `/metrics` | — | Prometheus 指标（运行时长、版本、各状态部署计数；仅聚合格） |
| GET | `/api/auth/oidc/start` | — | 发起 Devops-Glue 单点登录（302 到 Glue 授权页） |
| POST | `/api/logout` | ✅ | 吊销当前会话（立即失效，幂等）并清除 cookie |
| GET | `/api/me` | ✅ | 当前用户信息 |
| **项目与标签** | | | |
| GET | `/api/projects` | ✅ | CI 项目列表（含最新 Tag） |
| GET | `/api/projects/{p}/pipeline` | ✅ | 项目 Pipeline 状态 |
| GET | `/api/projects/{p}/tags` | ✅ | 项目所有 Tag |
| GET | `/api/tags` | ✅ | 标签库（服务器 tags 去重聚合） |
| **CI 构建管理（代理 CI HTTP API）** | | | |
| GET | `/api/ci/projects` | 🔑 | CI 项目列表（`cd.build-manage`） |
| GET | `/api/ci/projects/{pid}/builds` | 🔑 | CI 项目构建历史 |
| POST | `/api/ci/projects/{pid}/build` | 🔑 | 触发构建（分支/Tag + 自定义变量，`ci.trigger`） |
| GET | `/api/ci/projects/{pid}/builds/{bid}/log` | 🔑 | 构建控制台日志（流式） |
| GET | `/api/ci/projects/{pid}/builds/{bid}/pipeline-log` | 🔑 | Jenkins pipeline 阶段日志 |
| POST | `/api/ci/projects/{pid}/builds/{bid}/retry` | 🔑 | 重试构建（`ci.trigger`） |
| POST | `/api/ci/projects/{pid}/builds/{bid}/cancel` | 🔑 | 取消构建（`ci.trigger`） |
| GET | `/api/ci/projects/{pid}/variables` | 🔑 | CI 项目构建变量 |
| GET | `/api/ci/projects/{pid}/branches` | 🔑 | 仓库分支列表（仅分支；保留兼容 / 回退用） |
| GET | `/api/ci/projects/{pid}/refs` | 🔑 | ref 候选值：分支 + Tag（返回 `branches` 与 `tags` 两个数组；老 Glue 回退时 tags 为空） |
| GET | `/api/ci/health` | 🔑 | CI API 连通性检查 |
| **服务器** | | | |
| GET | `/api/servers` | ✅ | 服务器列表 |
| POST | `/api/servers` | 🔑 | 添加服务器（`cd.server-manage`） |
| PUT | `/api/servers/{id}` | 🔑 | 更新服务器 |
| DELETE | `/api/servers/{id}` | 🔑 | 删除服务器 |
| GET | `/api/servers/status` | ✅ | 服务器连通状态 |
| POST | `/api/servers/test-connection` | 🔑 | 保存前测试 SSH 连接 |
| POST | `/api/servers/detect-container` | 🔑 | 探测目标机 Docker/Podman 引擎（`cd.server-manage`） |
| POST | `/api/servers/{id}/trust` | 🔑 | 信任变更后的 SSH 主机密钥 |
| **部署与回滚（SSH / Compose）** | | | |
| POST | `/api/deploy` | 🔑 | 部署（`cd.deploy-manage`；命中审批规则时返回 `pending` + `approval_id`；`scheduled_at` 定时发布） |
| POST | `/api/deploy-stream` | 🔑 | 部署（SSE 实时日志流） |
| POST | `/api/deploy/cancel` | ✅ | 取消进行中的部署（按 `deploy_id` 或 `project`） |
| POST | `/api/stop` | 🔑 | 停止目标服务器服务（`cd.deploy-manage`） |
| POST | `/api/deploy/rollback` | 🔑 | 回滚：回滚一步 / 回滚到指定 tag / 重放上次成功快照 |
| POST | `/api/deploy/rollback-stream` | 🔑 | 回滚（SSE 实时日志流） |
| **K8s 部署** | | | |
| POST | `/api/deploy-k8s-check` | 🔑 | 预检：YAML Deployment 名称 vs 集群存量资源（`cd.deploy.k8s`） |
| POST | `/api/deploy-k8s` | 🔑 | K8s 部署 — kubectl/Helm/ArgoCD/FluxCD（`cd.deploy.k8s`） |
| POST | `/api/deploy-k8s-stream` | 🔑 | K8s 部署（SSE 实时日志流） |
| POST | `/api/stop-k8s` | 🔑 | 停止 K8s 部署（`cd.deploy.k8s`） |
| GET | `/api/deploy-logs` | ✅ | 部署记录查询（分页） |

> kubectl 的 `image_mode` 留空时按请求是否带 `path` 推导：有 `path` 走 `apply`，无 `path` 走 `setimage`。Web 控制台默认发送 `setimage` 并清空 `path`；旧脚本若仍带 `path`，需显式传 `image_mode=setimage` 才会切换到新路径。
>
> 旧的 `deploy_type=k8s` 入口仅为兼容保留，正式入口是 `k8s/{kubectl|helm|argocd|fluxcd}`，新功能只在后者维护。

| **审批** | | | |
| GET | `/api/approvals` | ✅ | 审批单列表（管理者见全部、普通用户见本人；过滤：status/project/deploy_kind/active/mine） |
| GET | `/api/approvals/badge` | ✅ | 待审批红点计数（待我审批 + 我的待执行） |
| GET | `/api/approvals/{id}` | ✅ | 审批单详情（含完整参数快照） |
| POST | `/api/approvals/{id}/approve` | ✅ | 批准（super_admin、持 `cd.deploy.approve`、或规则指定的审批人/角色；原子操作；不得自批） |
| POST | `/api/approvals/{id}/reject` | ✅ | 驳回（附备注） |
| POST | `/api/approvals/{id}/cancel` | ✅ | 申请人撤回自己的 pending/approved（执行前）单据；super_admin 可撤回他人 |
| POST | `/api/approvals/{id}/execute` | ✅ | 申请人凭已批准单执行（JSON，供 API 集成） |
| POST | `/api/approvals/{id}/execute-stream` | ✅ | 申请人凭已批准单执行（SSE 实时日志流） |
| GET | `/api/approval-rules` | 🔑 | 审批规则列表（`cd.deploy.approve`） |
| PUT | `/api/approval-rules/{project}` | 🔑 | 创建/更新项目审批规则 |
| DELETE | `/api/approval-rules/{project}` | 🔑 | 删除项目审批规则 |
| GET | `/api/roles` | 🔑 | 角色列表（供审批规则选择审批角色） |
| **机器人** | | | |
| GET | `/api/bots` | ✅ | 通知机器人列表 |
| POST | `/api/bots` | 🔑 | 添加机器人（`cd.notification-manage`） |
| DELETE | `/api/bots/{id}` | 🔑 | 删除机器人 |
| **监控** | | | |
| GET | `/api/monitor/status` | — | 监控子系统状态（公开，返回 `monitoring_enabled`） |
| GET | `/api/monitor/servers` | 🔑 | 监控服务器列表 |
| GET | `/api/monitor/system/{id}` | 🔑 | 服务器系统资源（`cd.monitor.system`） |
| GET | `/api/monitor/nodes/{id}` | 🔑 | K8s 节点指标（`cd.monitor.system`） |
| GET | `/api/monitor/pods/{id}` | 🔑 | K8s Pod 指标 |
| GET | `/api/monitor/pod-detail/{id}` | 🔑 | 单 Pod 详情（容器、重启次数、所在节点） |
| GET | `/api/monitor/docker/{id}` | 🔑 | Docker/Podman 容器指标 |
| **自定义监控** | | | |
| GET | `/api/custom-monitors` | ✅ | 自定义监控列表 |
| POST | `/api/custom-monitors` | 🔑 | 创建自定义监控（`cd.server-manage`） |
| PUT | `/api/custom-monitors/{id}` | 🔑 | 更新自定义监控 |
| DELETE | `/api/custom-monitors/{id}` | 🔑 | 删除自定义监控 |
| POST | `/api/custom-monitors/{id}/test` | 🔑 | 测试运行（解析预览 + 诊断信息） |
| **告警** | | | |
| GET | `/api/alerts` | ✅ | 告警规则列表 |
| POST | `/api/alerts` | 🔑 | 创建告警规则（`cd.monitor.alert`） |
| PUT | `/api/alerts/{id}` | 🔑 | 更新告警规则 |
| DELETE | `/api/alerts/{id}` | 🔑 | 删除告警规则 |
| GET | `/api/alerts/resource-types` | ✅ | 可选资源类型/指标清单 |
| POST | `/api/alerts/check` | 🔑 | 立即触发一轮告警检查 |
| **制品仓库（镜像仓库）** | | | |
| GET | `/api/registry/repositories` | 🔑 | 镜像仓库列表（`cd.image-registry`；Harbor 或标准 registry:2，由 Glue 契约下发的 `registry_type` 决定） |
| GET | `/api/registry/artifacts/{id}` | 🔑 | 仓库 Tag/Artifact 列表 |
| GET | `/api/registry/scan/report/{id}/{tag}` | 🔑 | Tag 漏洞扫描报告（仅 Harbor） |
| POST | `/api/registry/scan/trigger/{id}/{tag}` | 🔑 | 触发漏洞扫描（仅 Harbor，标准 registry 返回 `errors.scan_unsupported`） |
| POST | `/api/registry/sync` | 🔑 | 触发镜像仓库同步 |
| GET | `/api/registry/config` | 🔑 | 仓库同步配置：`interval` 及仓库类型/能力（`registry_type`、`capabilities`） |
| PUT | `/api/registry/config` | 🔑 | 更新仓库同步间隔（分钟，`0` = 关闭） |
| **Web Shell 与用户** | | | |
| WS | `/ws/terminal/{id}` | 🔑 | Web Shell 终端（`cd.webshell`；经 `cd_token` HttpOnly cookie 鉴权） |
| POST | `/api/upload/{id}` | 🔑 | SFTP 文件上传（`cd.webshell`） |
| GET | `/api/users` | 🔑 | 用户列表（供审批规则选择审批人，需 `cd.deploy.approve`；账号管理统一在 CI 侧） |
| **Webhook 配置管理** | | | |
| GET | `/api/webhooks` | ✅ | Webhook 配置列表 |
| POST | `/api/webhooks` | 🔑 | 创建 Webhook（需 `cd.notification-manage`） |
| PATCH | `/api/webhooks/{wid}` | 🔑 | 更新 Webhook（名称/关联 Bot） |
| DELETE | `/api/webhooks/{wid}` | 🔑 | 删除 Webhook 及全部事件 |
| POST | `/api/webhooks/{wid}/toggle` | 🔑 | 启用/禁用 Webhook |
| GET | `/api/webhooks/{wid}/events` | 🔑 | Webhook 事件分页列表（`cd.notification-manage`） |
| DELETE | `/api/webhooks/events/{eid}` | 🔑 | 删除单条事件 |
| POST | `/api/webhooks/events/{eid}/forward` | 🔑 | 手动转发事件到指定 Bot（`cd.notification-manage`） |
| **Webhook 公开接收端点** | | | |
| POST | `/api/webhooks/receive/{token}` | — | CI/Jenkins/GitLab 等外部系统的公开接收端点（URL 路径 token 鉴权） |
| GET | `/` | — | 前端 SPA |
