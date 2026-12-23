# Devops-CD — User Manual

> For daily users: developers, ops, testers. Covers system overview, deployment operations, custom monitoring, and API reference.

## 1. Overview

Devops-Glue CD is a continuous deployment service that works alongside [Devops-Glue API](https://github.com/jeanslw/Devops-Glue.git) to deploy Harbor images to Docker, Podman or Kubernetes clusters. A unified panel handles project selection, tag confirmation, deployment execution, log viewing, and notification dispatch.

```
CI (Jenkins / GitLab CI / Custom_Push)
  → build + push → Harbor
  → scan-sync → ci_pipeline_artifacts

CD Panel (this project)
  → Select project + tag
  → Select deployment mode + target server
  → SSH / API-driven deployment
  → Real-time log streaming
  → Persist to cd_deploy_logs
  → Webhook notification (DingTalk / WeCom / Custom)
```

## 2. Features

| Module | Description |
|--------|-------------|
| Deployment | Select CI project → choose tag → pick deployment mode → start deployment |
| Deploy Modes | SSH command, Ansible, Compose on Docker/Podman, K8s kubectl/Helm/ArgoCD/FluxCD |
| CI Build Management | Trigger Jenkins/GitLab CI builds, view build history and build logs (HTTP proxy to CI API) |
| Webhook Receiver | Receive CI build/deploy events, auto-forward to DingTalk/WeCom/custom bots, browse event history |
| Monitoring | CPU, memory, disk, Docker/Podman containers, K8s nodes/pods |
| Custom Monitors | Execute custom SSH commands and parse CSV/KV/JSON output into custom metrics |
| Alerts | Threshold-based resource alerts, push via DingTalk/WeCom/custom webhooks |
| Deployment Approval | Per-project approval rules; gated deploys queue as tickets — approve/reject/cancel, scheduled publish, badge reminders, requester-triggered execution with live logs |
| Web Shell | In-browser SSH terminal, SFTP file upload |
| Artifact Registry | Harbor image browsing and vulnerability scanning |
| Server Management | Server CRUD, tag-based grouping, SSH/Docker/Podman/K8s types; container type can be detected from the host |

## 3. Deployment Modes

| Type | Mode | Description |
|------|------|-------------|
| SSH (single host) | Custom Command | Shell script with `{image}` `{tag}` `{project}` placeholders |
| SSH (single host) | Ansible Playbook | `ansible-playbook -e image={image} -e tag={tag}` |
| Compose (Docker / Podman) | Remote YAML | Rewrite `IMAGE`/`TAG` in the remote `.env` → Compose up (`docker-compose` / `docker compose` / `podman compose` / `podman-compose`) |
| Compose (Docker / Podman) | Inline YAML | Target directory must already exist → precheck → SFTP upload compose YAML → startup |
| K8s kubectl | SSH | `kubectl set image` by default; YAML `apply` is advanced |
| K8s Helm | SSH kubectl | `helm upgrade --install` + version verification |
| K8s Argo CD | REST API | PUT image → sync → poll until Healthy |
| K8s Flux CD | SSH kubectl | PATCH resource → wait for ready |

### Rollback (回滚)

When a deployment goes wrong, roll back to a previous successful version directly from the deploy page:

- **K8s kubectl / helm / argocd** ("Rollback one step"): native cluster rollback — `kubectl rollout undo`, `helm rollback --wait`, or the ArgoCD `rollback` API — using the latest successful deployment as context.
- **Rollback to a specific tag** ("Rollback to tag"): re-runs the previous successful deployment with the chosen tag (works for all modes).
- **ssh / compose / fluxcd** (no native undo): replays the previous successful deployment (a different tag) using its stored parameter snapshot.

Rollback output is streamed live (SSE). If rollback approval is enabled, the rollback is queued for approval first. Legacy deployments (before v1.5.0) have no parameter snapshot and cannot be rolled back.

## 4. Custom Resource Monitoring

> Execute arbitrary commands on target servers via SSH and parse output into structured metrics. Supports CSV (header + rows), KV (key=value), and JSON formats.

### 4.1 Setup

1. Open the "Custom Resources" page
2. Fill in **resource name**, **monitor command**, and select **output format**
3. Add **metrics**: specify field key, metric name, and unit
4. Select **target servers** (SSH, Docker or Podman type)
5. Click "Test" to verify parsing

### 4.2 Examples

**Disk space monitoring:**
```bash
LANG=C df -h --type=ext4 --type=xfs
```
Format: Auto → Metrics: `Use%` (%), `Avail` (GB)

**GPU monitoring:**
```bash
nvidia-smi --query-gpu=index,name,temperature.gpu,fan.speed --format=csv
```
Format: CSV → Metrics: `temperature.gpu` (°C), `fan.speed` (%)

**Memory monitoring:**
```bash
free -m
```
Format: Auto → Metrics: `used` (MB), `available` (MB)

**Process count:**
```bash
ps aux | wc -l
```
Format: Auto (single value, no metrics needed)

### 4.3 Troubleshooting

If test results show `—` for values:
- Expand "Raw Output" to see actual headers
- Ensure `field_key` **exactly matches** the header (case-sensitive)
- For non-English locales, prefix commands with `LANG=C`
- The diagnostic panel shows available headers vs. configured keys

## 5. Alert Rules

Set threshold alerts for system resources, Docker/Podman containers, K8s pods, and custom monitors.

| Resource Type | Description |
|---------------|-------------|
| CPU | 1-minute load average ÷ core count |
| Memory | Used percentage |
| Disk | Root partition usage |
| Docker/Podman CPU/Memory | Per-container resource usage |
| Pod CPU/Memory | K8s pod resource usage |
| Process CPU/Memory | Top process monitoring |
| Custom | Custom monitor metrics (select monitor + metric) |

The system checks periodically (`ALERT_CHECK_INTERVAL`, default 60s) and sends notifications via configured bots when thresholds are exceeded.

#### Alert Template Variables

An alert rule's `template` is optional; leave it empty for the default message. The same list is shown in the alert form (`alerts.templatePlaceholder` in `frontend/src/locales/en.json`) and defined in `ALERT_TEMPLATE_FIELDS` in `backend/services/notification.py`.

| Placeholder | Description |
|-------------|-------------|
| `{time}` | Alert time (UTC, `YYYY-MM-DD HH:MM:SS`) |
| `{server}` | Server name |
| `{host}` | Server host |
| `{resource_name}` | Localized resource name (e.g. `Memory` / `内存`) |
| `{resource}` | Same as `{resource_name}` |
| `{value}` | Measured value (%) |
| `{threshold}` | Configured threshold (%) |
| `{name}` | Entity or metric name (containers, pods, processes, custom metrics) |
| `{type_name}` | Localized sub-type (`Pod` / `Container` / `Process`) |
| `{unit}` | Metric unit |
| `{raw}` | Raw collected metric text |
| `{entity}` | Entity label |
| `{metric}` | Metric name |

`{resource_name}` and `{type_name}` follow the template language: a template containing Chinese text produces Chinese names, an English template produces English names, and an empty or placeholder-only template uses `NOTIFY_DEFAULT_LANG` (`en` by default).

## 6. CI Build Management

The **Build Management** menu proxies requests to Devops-Glue (CI) HTTP API, enabling Jenkins/GitLab CI build triggering, build history, and console logs directly from the CD dashboard.

### 6.1 Prerequisites

- Admin has configured `.env` with `CI_API_URL` and `CI_API_TOKEN` (or fallback `CI_ADMIN_USER`/`CI_ADMIN_PASS`) and restarted the service (see Admin Manual §2.4 and §8).
- Your user has CD login access (`systems` contains `"cd"`).

### 6.2 Daily Usage

1. Open **Build Management** from the sidebar.
2. Pick a project from the list — latest build status is shown at a glance.
3. Click **Trigger Build**: select a branch/tag (the dropdown is grouped into "Branches" and "Tags" — a branch and a tag may share a name, so the groups keep it unambiguous), optionally pass custom build variables, and submit. If the list is empty or the CI/Git link is broken, check CI connectivity (`GET /api/ci/health`).
4. Builds appear in the history list. Click the log icon to view real-time console output (streaming from CI API).

### 6.3 Notes

- Build history and logs are fetched on-demand from CI; CD stores no build artifact locally.
- Write operations are performed on CI system via API — they are governed by CI permissions.

## 7. Webhook Receiver & Event Forwarding

The **Notification Mgmt → WebHook** menu lets you create token-authenticated public endpoints for CI/Jenkins/GitLab to push build-completion events into CD, with optional auto-forwarding to notification bots.

### 7.1 Concepts

| Term | Meaning |
|------|---------|
| Webhook Config | An endpoint definition with a unique 32-char random token URL |
| Linked Bot | Optional `cd_bots` entry — every incoming event is automatically forwarded to this bot |
| Event | A received POST payload stored in `cd_webhook_events`, with timestamp and forward status |

### 7.2 Creating a Webhook

1. Open **Notification Mgmt → WebHook** → **+ Create Webhook** (requires `cd.notification-manage` permission).
2. Enter a **name** (e.g. `Jenkins Build OK`), and optionally select a **notification bot** for auto-forwarding.
3. After save, the system shows the public endpoint:
   ```
   https://<cd-host>:8081/api/webhooks/receive/<32-char-token>
   ```
4. Copy-paste the endpoint into Jenkins Pipeline / GitLab CI post-build step:
   ```bash
   curl -s -S -X POST "<endpoint>" \
     -H "Content-Type: application/json" \
     -d "{\\"project\\":\\"$JOB_NAME\\",\\"tag\\":\\"$TAG\\",\\"image\\":\\"$IMAGE:$TAG\\",\\"built_at\\":\\"$(date +'%Y%m%d%H%M%S')\\"}"
   ```
   > Use **double quotes** around `-d` payload so `$VAR`/`$(cmd)` shell expansions work; prefer `jq` to avoid escaping errors.

### 7.3 Payload Recommended Fields

No strict schema — any JSON is accepted. The following fields are detected and used when formatting bot messages:

`project`, `tag`, `image`, `built_at` (or `time`), `status`, `target`, `mode`.

#### Bot Template Variables

Custom Bot templates support the following placeholders (also shown in the Bot form via `bots.templatePlaceholder` in `frontend/src/locales/en.json` and defined in `BOT_TEMPLATE_FIELDS` in `backend/services/notification.py`):

| Placeholder | Description |
|-------------|-------------|
| `{time}` | Notification time (UTC, `YYYY-MM-DD HH:MM:SS`) |
| `{project}` | Project / Job name |
| `{tag}` | Deployed tag |
| `{status}` | Deploy status (`✅ Success` / `❌ Failed` / `⚠️ Partial success x/y`) |
| `{image}` | Full image with tag |
| `{target}` | Deploy target list |
| `{mode}` | Deploy mode |

A template containing Chinese text outputs `{status}` and `{mode}` in Chinese; an English template outputs English; an empty or placeholder-only template uses `NOTIFY_DEFAULT_LANG` (`en` by default).

### 7.4 Event Browsing & Actions

- Click the **View Events** button on a Webhook row to browse paginated history (default 20/page, max 100).
- Events show `payload` (raw JSON), `received_at`, `forwarded` status, `forwarded_at`.
- **Manual forward**: choose a Bot and retry forwarding any event — useful when Bot was temporarily unreachable.
- **Delete event**: clean up old or oversized payloads.

### 7.5 Disable / Enable / Delete

- Use the **Disable** / **Enable** button on the list to quickly disable a Webhook without deleting it — disabled endpoints return 404.
- Delete a Webhook permanently removes all its events.

## 8. Project Structure

```
devops_cd/
├── main.py              # Entry point
├── backend/
│   ├── routers/         # API routes (18 modules: + oidc, auth, approvals, webhooks, ci_build)
│   ├── services/        # Business logic layer
│   └── deployers/       # Deployers (SSH/Compose/kubectl/ArgoCD/FluxCD/Helm)
├── frontend/            # Vue 3 source
├── static/              # Frontend build output
├── database/            # DB scripts
└── docs/                # Documentation
```

## 9. API Reference

### Auth Legend

| Symbol | Meaning |
|:------:|---------|
| — | No authentication required |
| ✅ | Login required (Bearer Token via `Authorization` header, or the `cd_token` HttpOnly cookie issued at login) |
| 🔑 | Login + a specific `cd.*` permission required (permission key shown in the description) |

### Endpoints

| Method | Path | Auth | Description |
|--------|------|:----:|-------------|
| **System & Auth** | | | |
| GET | `/health` | — | Health check |
| GET | `/api/info` | — | Public info (version, DB type/status, uptime) |
| GET | `/metrics` | — | Prometheus metrics (uptime, version, deploy counts by status; aggregates only) |
| GET | `/api/auth/oidc/start` | — | Start Devops-Glue single sign-on (302 to the Glue consent page) |
| POST | `/api/logout` | ✅ | Revoke current session (immediately invalid, idempotent) and clear cookie |
| GET | `/api/me` | ✅ | Current user info |
| **Projects & Tags** | | | |
| GET | `/api/projects` | ✅ | CI project list with latest tag |
| GET | `/api/projects/{p}/pipeline` | ✅ | Project pipeline status |
| GET | `/api/projects/{p}/tags` | ✅ | All tags for a project |
| GET | `/api/tags` | ✅ | Tag library (deduplicated from server tags) |
| **CI Build (HTTP proxy to CI API)** | | | |
| GET | `/api/ci/projects` | 🔑 | CI project list (`cd.build-manage`) |
| GET | `/api/ci/projects/{pid}/builds` | 🔑 | Build history for a CI project |
| POST | `/api/ci/projects/{pid}/build` | 🔑 | Trigger build — branch/tag + custom variables (`ci.trigger`) |
| GET | `/api/ci/projects/{pid}/builds/{bid}/log` | 🔑 | Build console log (streaming) |
| GET | `/api/ci/projects/{pid}/builds/{bid}/pipeline-log` | 🔑 | Jenkins pipeline stage log |
| POST | `/api/ci/projects/{pid}/builds/{bid}/retry` | 🔑 | Retry build (`ci.trigger`) |
| POST | `/api/ci/projects/{pid}/builds/{bid}/cancel` | 🔑 | Cancel build (`ci.trigger`) |
| GET | `/api/ci/projects/{pid}/variables` | 🔑 | CI project build variables |
| GET | `/api/ci/projects/{pid}/branches` | 🔑 | Git branch list (branches only; kept for compatibility / fallback) |
| GET | `/api/ci/projects/{pid}/refs` | 🔑 | Ref candidates: branches + tags (returns the `branches` and `tags` arrays; tags is empty on the older-Glue fallback) |
| GET | `/api/ci/health` | 🔑 | CI API connectivity check |
| **Servers** | | | |
| GET | `/api/servers` | ✅ | Server list |
| POST | `/api/servers` | 🔑 | Add server (`cd.server-manage`) |
| PUT | `/api/servers/{id}` | 🔑 | Update server (`cd.server-manage`) |
| DELETE | `/api/servers/{id}` | 🔑 | Delete server (`cd.server-manage`) |
| GET | `/api/servers/status` | ✅ | Server connectivity status |
| POST | `/api/servers/test-connection` | 🔑 | Test SSH connection before saving (`cd.server-manage`) |
| POST | `/api/servers/detect-container` | 🔑 | Detect Docker/Podman engines on the target host (`cd.server-manage`) |
| POST | `/api/servers/{id}/trust` | 🔑 | Trust the server's changed SSH host key (`cd.server-manage`) |
| **Deploy & Rollback (SSH / Compose)** | | | |
| POST | `/api/deploy` | 🔑 | Deploy (`cd.deploy-manage`; returns `pending` + `approval_id` when an approval rule matches; `scheduled_at` for scheduled publish) |
| POST | `/api/deploy-stream` | 🔑 | Deploy with SSE live log stream |
| POST | `/api/deploy/cancel` | ✅ | Cancel a running deployment (by `deploy_id` or `project`) |
| POST | `/api/stop` | 🔑 | Stop services on target servers (`cd.deploy-manage`) |
| POST | `/api/deploy/rollback` | 🔑 | Rollback: one step / to a tag / replay last successful snapshot (`cd.deploy-manage`) |
| POST | `/api/deploy/rollback-stream` | 🔑 | Rollback with SSE live log stream |
| **K8s Deploy** | | | |
| POST | `/api/deploy-k8s-check` | 🔑 | Pre-check: YAML Deployment name vs existing cluster resources (`cd.deploy.k8s`) |
| POST | `/api/deploy-k8s` | 🔑 | K8s deploy — kubectl/Helm/ArgoCD/FluxCD (`cd.deploy.k8s`) |
| POST | `/api/deploy-k8s-stream` | 🔑 | K8s deploy with SSE live log stream |
| POST | `/api/stop-k8s` | 🔑 | Stop K8s deployment (`cd.deploy.k8s`) |
| GET | `/api/deploy-logs` | ✅ | Deployment log query (paged) |

> For kubectl, an empty `image_mode` is derived from `path`: with `path` it uses `apply`, without `path` it uses `setimage`. The web console sends `setimage` and clears `path`; older scripts that still send `path` must pass `image_mode=setimage` explicitly to opt into the new path.
>
> The legacy `deploy_type=k8s` entry is kept for compatibility only. The supported entry is `k8s/{kubectl|helm|argocd|fluxcd}`, and new features are maintained there.

| **Approvals** | | | |
| GET | `/api/approvals` | ✅ | Approval tickets (managers see all, users see their own; filters: status/project/deploy_kind/active/mine) |
| GET | `/api/approvals/badge` | ✅ | Pending badge count (to approve + to execute) |
| GET | `/api/approvals/{id}` | ✅ | Approval detail incl. full parameter snapshot |
| POST | `/api/approvals/{id}/approve` | ✅ | Approve (super_admin, holders of `cd.deploy.approve`, or the rule's approvers / approver_role; atomic; no self-approval) |
| POST | `/api/approvals/{id}/reject` | ✅ | Reject with note |
| POST | `/api/approvals/{id}/cancel` | ✅ | Applicant cancels own pending/approved ticket (before execution); super_admin can cancel others |
| POST | `/api/approvals/{id}/execute` | ✅ | Requester executes approved ticket (JSON; for API integrations) |
| POST | `/api/approvals/{id}/execute-stream` | ✅ | Requester executes with SSE live log stream |
| GET | `/api/approval-rules` | 🔑 | Approval rules list (`cd.deploy.approve`) |
| PUT | `/api/approval-rules/{project}` | 🔑 | Create/update a project's approval rule (`cd.deploy.approve`) |
| DELETE | `/api/approval-rules/{project}` | 🔑 | Delete a project's approval rule (`cd.deploy.approve`) |
| GET | `/api/roles` | 🔑 | Role list for picking approver roles (`cd.deploy.approve`) |
| **Bots** | | | |
| GET | `/api/bots` | ✅ | Notification bots list |
| POST | `/api/bots` | 🔑 | Add bot (`cd.notification-manage`) |
| DELETE | `/api/bots/{id}` | 🔑 | Delete bot (`cd.notification-manage`) |
| **Monitoring** | | | |
| GET | `/api/monitor/status` | — | Monitoring subsystem status (public; returns `monitoring_enabled`) |
| GET | `/api/monitor/servers` | 🔑 | Monitor server list (`cd.resource-monitor`) |
| GET | `/api/monitor/system/{id}` | 🔑 | Server system resources (`cd.monitor.system`) |
| GET | `/api/monitor/nodes/{id}` | 🔑 | K8s node metrics (`cd.monitor.system`) |
| GET | `/api/monitor/pods/{id}` | 🔑 | K8s pod metrics (`cd.monitor.app`) |
| GET | `/api/monitor/pod-detail/{id}` | 🔑 | Single pod detail — containers, restarts, node (`cd.monitor.app`) |
| GET | `/api/monitor/docker/{id}` | 🔑 | Docker/Podman container metrics (`cd.monitor.app`) |
| **Custom Monitors** | | | |
| GET | `/api/custom-monitors` | ✅ | Custom monitor list |
| POST | `/api/custom-monitors` | 🔑 | Create custom monitor (`cd.server-manage`) |
| PUT | `/api/custom-monitors/{id}` | 🔑 | Update custom monitor |
| DELETE | `/api/custom-monitors/{id}` | 🔑 | Delete custom monitor |
| POST | `/api/custom-monitors/{id}/test` | 🔑 | Test run — parse preview + diagnostics |
| **Alerts** | | | |
| GET | `/api/alerts` | ✅ | Alert rules list |
| POST | `/api/alerts` | 🔑 | Create alert rule (`cd.monitor.alert`) |
| PUT | `/api/alerts/{id}` | 🔑 | Update alert rule |
| DELETE | `/api/alerts/{id}` | 🔑 | Delete alert rule |
| GET | `/api/alerts/resource-types` | ✅ | Resource types/metrics available for rules |
| POST | `/api/alerts/check` | 🔑 | Trigger an immediate alert check cycle |
| **Artifact Registry** | | | |
| GET | `/api/registry/repositories` | 🔑 | Registry repository list (`cd.image-registry`; Harbor or standard registry:2, selected via the `registry_type` delivered by the Glue contract) |
| GET | `/api/registry/artifacts/{id}` | 🔑 | Repository tag/artifact list |
| GET | `/api/registry/scan/report/{id}/{tag}` | 🔑 | Tag vulnerability scan report (Harbor only) |
| POST | `/api/registry/scan/trigger/{id}/{tag}` | 🔑 | Trigger a vulnerability scan (Harbor only; standard registry returns `errors.scan_unsupported`) |
| POST | `/api/registry/sync` | 🔑 | Trigger a registry sync |
| GET | `/api/registry/config` | 🔑 | Sync interval plus repo type/capabilities (`registry_type`, `capabilities`) |
| PUT | `/api/registry/config` | 🔑 | Update registry sync interval (minutes; `0` = off) |
| **Web Shell & Users** | | | |
| WS | `/ws/terminal/{id}` | 🔑 | Web Shell terminal (`cd.webshell`; auth via `cd_token` HttpOnly cookie) |
| POST | `/api/upload/{id}` | 🔑 | SFTP file upload (`cd.webshell`) |
| GET | `/api/users` | 🔑 | User list (for picking approvers in approval rules, requires `cd.deploy.approve`; account management lives in CI) |
| **Webhooks (notification management)** | | | |
| GET | `/api/webhooks` | ✅ | Webhook config list |
| POST | `/api/webhooks` | 🔑 | Create webhook (requires `cd.notification-manage`) |
| PATCH | `/api/webhooks/{wid}` | 🔑 | Update webhook (name, linked Bot) |
| DELETE | `/api/webhooks/{wid}` | 🔑 | Delete webhook + all its events |
| POST | `/api/webhooks/{wid}/toggle` | 🔑 | Enable/disable webhook |
| GET | `/api/webhooks/{wid}/events` | 🔑 | Paginated event list for a webhook (`cd.notification-manage`) |
| DELETE | `/api/webhooks/events/{eid}` | 🔑 | Delete single event |
| POST | `/api/webhooks/events/{eid}/forward` | 🔑 | Manually forward event to a Bot (`cd.notification-manage`) |
| **Webhook receiver (public)** | | | |
| POST | `/api/webhooks/receive/{token}` | — | Public endpoint for CI/Jenkins/GitLab to push events (token in URL) |
| GET | `/` | — | Frontend SPA |
