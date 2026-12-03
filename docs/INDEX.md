# Devops-Glue CD Documentation

| Document | English | 中文 |
|----------|---------|------|
| User Manual | [USER_MANUAL.md](USER_MANUAL.md) | [USER_MANUAL_ZH.md](USER_MANUAL_ZH.md) |
| Admin Manual | [ADMIN_MANUAL.md](ADMIN_MANUAL.md) | [ADMIN_MANUAL_ZH.md](ADMIN_MANUAL_ZH.md) |
| FAQ | [FAQ.md](FAQ.md) | [FAQ_ZH.md](FAQ_ZH.md) |
| Changelog | [CHANGELOG.md](CHANGELOG.md) | [CHANGELOG_ZH.md](CHANGELOG_ZH.md) |
| Architecture | [ARCHITECTURE.md](ARCHITECTURE.md) | [ARCHITECTURE_ZH.md](ARCHITECTURE_ZH.md) |

## Container Engines / 容器引擎

Docker and Podman servers share the Compose deployment flow. Server types, Compose providers, private-registry configuration, authfile and rootless notes are in the "Container Engines (Docker / Podman)" section of the Administrator Manual.

Docker 与 Podman 服务器共用 Compose 部署流程；服务器类型、Compose 提供者、私有仓库配置、authfile 与 rootless 注意事项见管理员手册「容器引擎（Docker / Podman）」一节。

## Versioning / 版本管理

### 版本格式 Version Format

遵循语义化版本（SemVer）`MAJOR.MINOR.PATCH`，如 `1.5.0`。Tag 与 GitHub Release 统一加 `v` 前缀：`v1.5.0`。预发布版本追加后缀：`v1.5.0-beta`。

- `MAJOR`：不兼容的 API 变更或重大功能重构
- `MINOR`：向后兼容的新功能
- `PATCH`：向后兼容的 Bug 修复

### 分支规则 Branch Rules

| 分支 | 说明 | 示例 |
|---|---|---|
| `main` | 主干分支，功能开发的合并目标 | `main` |
| `release/X.Y.Z` | 发布分支，从 `main` 切出，发布后合回 | `release/1.5.0` |
| `feature/*`（可选） | 功能分支 | `feature/deploy-note` |
| `hotfix/*`（可选） | 紧急修复分支 | `hotfix/fix-token-expire` |

### Tag 与 Release Tag & Release

- **Tag 格式**：正式版 `vX.Y.Z`（如 `v1.5.0`）；预发布 `vX.Y.Z-{alpha|beta|rc|preview}`（如 `v1.5.0-beta`）
- **GitHub Release**：与 Tag 同名（`v1.5.0`），push Tag 后由 Actions 自动生成，包含自动整理的 Changelog
- **镜像发布**：push `vX.Y.Z` Tag 自动构建多架构镜像并推送 `ghcr.io/{owner}/devops-cd`

### 自动化流程 Automation

| Workflow | 触发条件 | 职责 |
|---|---|---|
| `ci.yml` | push 到 `main` / `release/**` / `vX.Y.Z` Tag；PR 到 `main` / `release/**` | 代码质量（ruff + pip-audit）、单元测试（Python 3.10/3.11/3.12）、前端构建 |
| `docker-publish.yml` | push `vX.Y.Z` Tag | 构建多架构镜像并推送 GHCR |
| `release.yml` | push `vX.Y.Z` Tag | 自动生成 GitHub Release（含 Changelog） |
| `security.yml` | 每次 push / PR | Python 语法检查 + 硬编码密钥扫描 |
| `codeql.yml` | push / PR 到 `main` / `release/**`；每周一 17:23 UTC 定时 | CodeQL 代码扫描（Python 后端 + JS/TS 前端，经 `.github/codeql/codeql-config.yml` 排除已知误报） |

### 变更记录 Changelog

CHANGELOG 每个版本条目使用三级格式 `## vX.Y.Z`（如 `## v1.5.0`），与 Tag、Release 保持一致。